# Build log

This log records the real defects found while building and reviewing the platform, how each was found, and
how it was fixed. Each fix has a test unless noted.

## Defects found and fixed

| # | Defect | How it was found | Fix | Test |
|---|---|---|---|---|
| 1 | Empty provider API key sent as `Authorization: Bearer `, which httpx rejects | Found during the early gateway runs | Send the header only when a key is set | `tests/test_contract.py` |
| 2 | Refund agent re-checked eligibility on refund results and looped | Reading the agent trace | Key the loop on `days_since_delivery` | `test_prompts_traces_agent_evals.py` |
| 3 | Module-level `app = create_app()` ran at import | Review of entrypoints | Use the uvicorn factory `app.main:create_app --factory` everywhere | smoke and compose config |
| 4 | Cache stats called `.decode()` on values the client had already decoded, so stats crashed | Found in review of the cache stats path | Removed the decode | `tests/test_cache.py` |
| 5 | Agent posted to `/chat/completions` (404) | Live run of the refund agent | Changed to `/v1/chat/completions` | agent test |
| 6 | Shared mock provider kept failure modes between tests, causing spurious 503s | Test order changed results | `make_harness` resets the mock before each test | suite-wide |
| 7 | Breaker test assumed beta was healthy while the shared mock failed both | Flaky failure in the breaker test | Test now asserts both breakers open and the next request gets 503 `all_providers_unavailable` | `tests/test_resilience.py` |
| 8 | Cache test failed while the breaker was still cooling down | Failure only after the breaker change | Wait out the 0.5 s test cooldown before the recovery check | `tests/test_cache.py` |
| 9 | Breaker counted a client disconnect as a provider failure | Logic review of cancelled calls | `Admission` tickets; a cancelled probe is released without a verdict | `tests/test_resilience.py` (cancelled-probe test) |
| 10 | A stale normal call finishing during half-open could decide the probe | Logic review | Results from calls started before a state change are ignored | `tests/test_resilience.py` (stale-call test) |
| 11 | Repair prompt read "theschema." | Reading the repair message in a trace | Fixed spacing; test asserts the exact text | `tests/test_guardrails.py` |
| 12 | Unread streams held budget reservations with no release | Logic review of streaming | Reaper settles unread streams at worst case after `STREAM_UNREAD_TIMEOUT_S` | `tests/test_streams.py` |
| 13 | Relay caught only httpx errors, so other exceptions left streams without an end | Logic review | Catch `Exception`, emit an error event, then `[DONE]` | `tests/test_streams.py` |
| 14 | Trace DLQ duplicated malformed entries when a batch failed | Logic review of the worker | Dead-letter each malformed entry once | `test_prompts_traces_agent_evals.py` |
| 15 | Eval hook returned 500 on malformed bodies and used `utcnow` | Contract review | Validation returns 400; timestamps use an aware UTC clock; uuid-based eval team names | `tests/test_contract.py` |
| 16 | A Postgres outage returned 500 | Failure-mode review | 503 `store_unavailable` with `Retry-After: 5` | `tests/test_streams.py` |
| 17 | Smoke chaos check was served from the cache, so the provider reported `cache` | First smoke run | Probe sends `cache-control: no-cache` and fails the provider it actually uses | `tests/smoke.sh` |
| 18 | Admin eval runs queued with empty prompt variables, so every case returned 422 and the report named a winner with 0 accuracy | Live eval run | Refund runs default to the refund variables; winner excludes versions with errors | `test_prompts_traces_agent_evals.py` |
| 19 | Eval worker crashed on a Redis timeout | Worker log | Catch `RedisError`, log, sleep, continue | not directly reproduced after the fix |
| 20 | Compose validation required `EVAL_API_KEY` on first deploy | `docker compose config` before first `up` | Eval worker moved to profile `evals`, which the deploy guide starts after the key exists | compose config |
| 21 | Stored cost float noise (`0.0025900000000000003`) | Admin spend view | Round trace costs to 6 dp; spend SQL `ROUND(..., 6)` | `test_prompts_traces_agent_evals.py` |
| 22 | Caddy did not receive `TOMATO_DOMAIN` from `.env` | Deploy-guide review | Passed through in compose; `.env.example` documents it | compose config |

## Where AI helped and where it did not

- The logic review of the breaker, streaming and budget code found the ordering and leak bugs (items 9–14).
  Each was then fixed and covered by a test.
- The live stack found defects that reading alone did not surface, including the eval winner with 0 accuracy
  (item 18) and the agent's wrong path (item 5).
- The load-test cause list in the README is a hypothesis. It has not been confirmed with a profiler.
