# Requirements audit

Status key: **done** = built and covered by a test or a measured run. **partial** = built with a known gap.
**missing** = not built. **measured-miss** = built and measured, target not met.

The brief's IDs (M1–M8, G1–G3) are mapped to capabilities as the build tracked them. Check that mapping
against the brief before submitting (see `SUBMISSION.md`).

| ID | Requirement | Where | Covering test or evidence | Status |
|---|---|---|---|---|
| M1 | OpenAI-compatible `POST /v1/chat/completions` with streaming | `app/gateway.py`, `app/upstream.py` | `tests/test_contract.py`; `tests/smoke.sh` stream check | done |
| M2 | Routing policies (cheapest, best, fastest, pinned model) and `model: "auto"` | `app/routing.py`, `app/pricing.py` | `tests/test_routing.py` (7 tests) | done |
| M3 | Retries, fallback, per-provider circuit breaker, `Retry-After` honoured | `app/resilience.py`, `app/gateway.py` | `tests/test_resilience.py` (19); fallback check in `tests/smoke.sh` | done |
| M4 | Semantic cache with team isolation, safety guards, and stats | `app/cache.py` | `tests/test_cache.py` (10) | partial: no vector index, no expiry deletion |
| M5 | Guardrails: PII redaction, blocked topics, JSON schema validation with one repair | `app/guardrails.py` | `tests/test_guardrails.py` (23) | done |
| M6 | Per-team budgets (INR, atomic reservation, reconciliation) and rpm limits | `app/limits.py` | `tests/test_limits.py` (9) | done |
| M7 | Prompt registry: versions, promote, rollback, audit | `app/registry.py`, `app/admin.py` | `tests/test_prompts_traces_agent_evals.py` | done |
| M8 | Evals and traces: eval runner and worker, trace stream with batched writes and DLQ | `app/evals.py`, `app/eval_runner.py`, `app/eval_worker.py`, `app/tracing.py`, `app/trace_worker.py` | `tests/test_prompts_traces_agent_evals.py`; live eval run | done |
| Agent | Refund agent that calls models only through the gateway | `app/agent.py`, `scripts/run_refund_agent.py` | agent tests in `tests/test_prompts_traces_agent_evals.py`; live run of 3 scenarios | done |
| G1 | Admin console: teams, keys, budgets, policies, prompts, traces, Pain→Proof | `app/static/admin.html`, `app/admin.py` | live self-test 8/8 on the running gateway; admin routes exercised in the live eval run | done |
| G2 | 50 concurrent streams; gateway overhead p95 under 50 ms | `scripts/loadtest.py`, `docs/LOAD_TEST_RESULTS.json`, in-memory key cache in `app/control.py` | After the changes: 47.86 / 46.99 / 45.23 ms (before: 96.74 / 50.95 / 106.32 ms) | met in 3 of 3 runs on a shared sandbox; not a production figure |
| G3 | Shadow traffic | `app/shadow.py`, sampled replay in `app/gateway.py`, `GET /api/admin/shadow`, admin section | `tests/test_shadow_flow.py`, `tests/test_shadow_ab.py` | built (sampled, background, not budgeted) |
| Bonus | A/B routing | `apply_ab` in `app/routing.py`, `x-tomato-variant` header | `tests/test_shadow_ab.py` | built |
| Bonus | MCP server | `scripts/mcp_server.py` (stdio JSON-RPC, tools `tomato_chat` and `tomato_health`) | `tests/test_mcp.py`; checked live against the gateway | built |
| Stand-out | Pain→Proof page, response headers, golden set, promote-winner | `app/static/admin.html`, `app/golden.py`, `app/gateway.py` | live eval run `run_d3172ce4ff`; response headers in smoke test | done |
| Contract | `X-Tomato-Chaos` header forces a provider failure | `app/gateway.py` | `tests/smoke.sh` chaos check; `tests/test_contract.py` | done |
| Contract | `"model": "auto"` routing | `app/routing.py` | `tests/test_routing.py`; smoke auto-routing check | done |
| Contract | `POST /api/eval/team` and `GET /api/eval/providers`, gated by `EVAL_HOOKS=1` | `app/main.py` | `tests/test_contract.py` (eval hook validation); smoke | done |
| Contract | 429 with `Retry-After` on rate or budget limit | `app/gateway.py`, `app/limits.py` | `tests/test_limits.py`; smoke rpm=1 check | done |
| Security | Admin endpoints behind `ADMIN_TOKEN`; only key hashes stored; no secrets in git | `app/admin.py`, `app/auth.py`, `.gitignore` | `tests/test_contract.py` (401 checks); secret scan of the repo | done |

## Test totals

155 passed (`pytest -q`). Per file: test_cache 10, test_contract 30, test_guardrails 23, test_limits 9,
test_prompts_traces_agent_evals 33, test_resilience 19, test_routing 7, test_streams 9.
`ruff check .` is clean and `ruff format --check .` reports all 40 files formatted.

## Not verified here

- The Dockerfile image build. The sandbox proxy blocks the base image registry, so only `docker compose config` was validated.
- Production latency. The load test ran on one shared 2-vCPU sandbox against a mock provider.
