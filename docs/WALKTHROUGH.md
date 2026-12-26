# Walkthrough: 20 questions

**1. Where does the hot path end?**
A request is complete when the provider's response, or its first streamed byte, is sent to the client.
Trace enqueueing is fire-and-forget with a 0.5 s timeout and never raises into the request, and cache writes are best effort.

**2. When does the breaker open?**
When its 30 s window holds at least `BREAKER_MIN_VOLUME` (10) results and the failure fraction reaches
`BREAKER_ERROR_RATE` (0.5). Chaos failures never reach the breaker.

**3. What does half-open do?**
After `BREAKER_COOLDOWN_S` (20 s) the breaker admits one probe. A success closes it and a failure reopens it.

**4. What happens if a probe's client disconnects?**
The probe is released without a verdict, so a disconnect is never counted against the provider.

**5. Why can a stale call not close the breaker?**
Results from calls that started before a state change are ignored, so a slow call cannot decide the probe.

**6. What makes a cache hit safe?**
The key must match on model, system prompt, tools, temperature, response format and prompt version. The team is a
column in the lookup, so teams never share entries.

**7. How is "similar but wrong" caught?**
Numbers, IDs and dates are fingerprinted from the raw request. A hash is stored, not the values. A mismatch is a
miss and counts as `wrong_answers_prevented`.

**8. What is never cached?**
Tool calls, errors, schema-invalid output, streams, and requests with `Cache-Control: no-cache`.

**9. How do budget races resolve?**
A Lua script reserves the worst-case cost atomically against the limit. Twenty concurrent 0.1 INR reservations
against a 0.5 INR budget let exactly five through (`test_reservations_are_atomic_under_concurrency`).

**10. What happens to the reservation after a call?**
It is reconciled to the provider's reported usage. On failure it is released.

**11. What if Redis is down?**
The rate limit fails open and is logged. The budget fails closed, with 503 `budget_unavailable`. Both are tested.

**12. What if Postgres is down?**
Requests that need the store return 503 `store_unavailable` with `Retry-After: 5`. Traces wait in the stream and
the trace worker retries writes three times before dead-lettering.

**13. When does streaming fall back to another provider?**
Only before the first streamed byte. After that, an error ends the stream with an `event: error` followed by `data: [DONE]`.

**14. What happens to a stream nobody reads?**
The reaper closes the upstream after `STREAM_UNREAD_TIMEOUT_S` (30 s) and settles the reservation at worst case,
so the budget is not leaked.

**15. What are the bad edges of the budget?**
Budgets reset monthly in UTC, not on each team's billing calendar. Worst-case reservation can briefly refuse a
request that would have fitted. That is the safe direction.

**16. How are injected responses from the chaos header kept out of production?**
The header only works when `EVAL_HOOKS=1`. Without it, the header is ignored.

**17. What does a guardrail do with a phone number in a prompt?**
It is replaced with a `[…_REDACTED]` token before the provider call, the cache embedding and the trace preview.
Devanagari digits are normalised first, so a number written in Hindi digits is still caught.

**18. What breaks first at 10x?**
The per-request Postgres key lookup and the several Redis round trips, on a single process. Those are the first
things to change.

**19. What breaks next?**
The cache scan (no vector index, and expired rows are filtered but not deleted) and the trace table, which grows without a
retention job.

**20. What is the honest status of the latency target?**
Not met in any of the three measured runs. Gateway overhead p95 was 96.74, 50.95 and 106.32 ms on a shared
2-vCPU sandbox against a mock provider. The next steps are in the README.
