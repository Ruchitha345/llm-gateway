# Tomato AI Platform

An OpenAI-compatible gateway in front of several LLM providers. Teams change two lines in their client,
`base_url` and the key, and get routing, fallbacks, budgets, a semantic cache, PII guardrails, a versioned
prompt registry, evals, traces and a dashboard. A refund-resolution agent runs on top of it and only talks to
models through the gateway.

## Pain -> feature -> outcome

| Tomato pain | What the platform does | Outcome (how it is shown) |
|---|---|---|
| **Unpredictable bill** | Per-team INR and token budgets. Each request reserves its worst-case cost before the provider call and is reconciled to the provider's reported usage afterwards. `max_tokens` is clamped to what is left. The admin Pain -> Proof page shows spend by team. | Measured by `tests/test_limits.py::test_reservations_are_atomic_under_concurrency`: twenty concurrent 0.1 INR reservations against a 0.5 INR budget let exactly five through. Forecast is an **estimate**: a linear run rate of month-to-date spend. |
| **Provider outage** | Retries with full-jitter backoff (honouring `Retry-After`), then fallback to the next provider. A per-provider circuit breaker stops sending traffic to a failing provider. Fallback happens only before the first streamed byte. | Measured by `tests/test_resilience.py` and `tests/smoke.sh`: with the chaos header failing the serving provider, the request still returns 200 and the response names the fallback. |
| **Unknown live prompt version** | Versioned prompt templates with variables. Promote and roll back through the API with no deploy. Every audit row records who promoted what. Every response returns `x-tomato-prompt-version`, and every trace stores it. | Measured by the live eval run below. Rollback and promote-winner were exercised on the running stack. |
| **Customer phone numbers in logs** | Redaction before the provider call, before the cache embedding, and in every trace preview. Covers Indian mobiles (with or without +91), Aadhaar, PAN and email. Devanagari digits are normalised first, and Hindi/English cue words catch non-standard digit runs. | Measured by `tests/test_guardrails.py` and `tests/test_streams.py::test_the_cache_embeds_only_redacted_text`. The admin PII box shows the redacted output. |

## Migrating a team

```diff
- client = OpenAI(base_url="https://api.openai.com/v1", api_key=os.environ["OPENAI_API_KEY"])
+ client = OpenAI(base_url="https://gateway.tomato.internal/v1", api_key=os.environ["TOMATO_KEY"])
```

Keep `model="auto"` to let the team's policy choose a provider, or name a model to pin one.

## Architecture

```
 client ──► Caddy (TLS) ──► gateway (FastAPI) ──► provider A / provider B (OpenAI-compatible)
                              │   ▲
                              │   └── admin console (static page, /api/admin/*)
                              ├──► Postgres + pgvector: teams, keys, prompts, traces, eval runs, semantic cache
                              ├──► Redis: rate limits, budget reservations, provider kill switches,
                              │           trace stream (XADD), eval job queue
                              └──► trace-worker: XREADGROUP → batched INSERT → dead-letter stream on failure
   eval-worker: BRPOP eval jobs → sends each golden case THROUGH the gateway → writes the report
   reference agent: refund tools (get_order, check_eligibility, issue_refund, escalate_to_human,
                    notify_customer) → only calls the gateway base_url
```

## Where the hot path ends

Admit (per-key rpm) → validate body → prompt render → guardrails (blocked topics, redaction) → cache lookup
→ route and fail over → budget reserve / reconcile → response.

The request is complete when the provider's response (or the first streamed byte) is sent. Trace enqueueing
is fire-and-forget with a 0.5 s timeout and never raises into the request. Cache writes are best effort.

## How the breaker opens and closes

Each provider has a rolling window of the last 30 s of results. The breaker **opens** only when the window
holds at least `BREAKER_MIN_VOLUME` results and the failure fraction reaches `BREAKER_ERROR_RATE`. While
**open** it refuses calls. After `BREAKER_COOLDOWN_S` it becomes **half-open** and admits exactly one probe.
A successful probe **closes** it. A failed probe **reopens** it.

Two details matter in review:
- Results from calls that started before a trip are ignored, so a slow call cannot close the breaker.
- A client that hangs up mid-call releases the probe without a verdict, so a disconnect is never counted
  against the provider.
- Chaos-header failures never reach the breaker, so a test cannot take a provider down for everyone.

## How the cache avoids wrong answers

A cache hit needs all of these:
1. The **key** matches: model, system prompt (after rendering and redaction), tools, temperature, response
   format and prompt version. The team is an isolation column, so teams never share entries.
2. The **similarity** clears `CACHE_THRESHOLD` (default 0.92) against the closest stored entry for that key.
3. The **entity fingerprint** matches. Numbers, IDs and dates are extracted from the raw request and only a
   hash is stored. If the wording is similar but a number differs, the lookup is a miss and the event is
   counted as `wrong_answers_prevented`.

Never cached: requests with tool calls, error responses, schema-invalid output, streams, and any request with
`Cache-Control: no-cache`.

## Run it locally

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
docker compose up -d postgres redis                  # or run local Postgres 16 with pgvector and Redis
export DATABASE_URL=postgresql://postgres@localhost:5432/tomato_test REDIS_URL=redis://localhost:6379/9
pytest -q                                            # 155 tests
ruff check .                                         # lint
```

Start a gateway against the mock provider:

```bash
uvicorn mock_provider.app:app --port 8081 &
PROVIDERS=alpha,beta ALPHA_BASE_URL=http://127.0.0.1:8081/v1 ALPHA_MODEL=mock-strong \
BETA_BASE_URL=http://127.0.0.1:8081/v1 BETA_MODEL=mock-fast ADMIN_TOKEN=change-me EVAL_HOOKS=1 \
uvicorn app.main:create_app --factory --port 8000 &
python -m app.trace_worker &
tests/smoke.sh http://127.0.0.1:8000                 # 11 contract checks
python scripts/run_refund_agent.py http://127.0.0.1:8000   # needs TOMATO_API_KEY
```

The deployment steps are in `DEPLOY.md`.

## Measured results

All numbers below were measured in this sandbox (2 vCPU VM; the gateway, the mock provider and the load
client share it). They are not production figures.

**Tests:** 155 pass, `ruff check` is clean.

**Smoke test:** `tests/smoke.sh` passes all 11 contract checks against the running gateway.

**Admin self-test:** all 8 checks pass on the running gateway.

**G2 load test** (`scripts/loadtest.py`, 50 concurrent streams, 200 streams per path per run, a warm-up
wave first). Gateway overhead is the p95 of the streams through the gateway minus the p95 of the same
streams sent straight to the mock provider.

Before the changes (one run, same host): 64.03 ms overhead p95. The changes were an in-memory API key
cache (`AUTH_CACHE_TTL_S=30`, cleared on team edits) and one batched Redis read for budget usage.
After the changes:

| Run | Gateway overhead p95 | Gateway overhead p50 | Direct p95 | Via-gateway p95 |
|---|---|---|---|---|
| 1 | 47.86 ms | 31.06 ms | 263.81 ms | 311.68 ms |
| 2 | 46.99 ms | 41.24 ms | 253.29 ms | 300.28 ms |
| 3 | 45.23 ms | 31.96 ms | 251.48 ms | 296.71 ms |

**Target: p95 overhead under 50 ms. Met in 3 of 3 runs** on this 2-vCPU sandbox, where the load client, the
mock provider and the gateway share the CPUs. These are not production figures: a separate host with more
cores is the fair test. The full data is in `docs/LOAD_TEST_RESULTS.json`.

Likely causes, in order: the load client, mock and gateway compete for two CPUs, so each request queues
behind the others; each request makes one Postgres query for the key lookup and several Redis round trips
for the rate limit, kill-switch checks and attempt counters; and every request spawns a trace task. What
I would do next is listed under *What I would do next*.

**Live eval run** (`refund-triage`, golden set of 15 refund cases, two prompt versions, two models, run by
the eval worker through the gateway):

| Prompt version | Model | Accuracy | p50 latency | Cost per case (INR) |
|---|---|---|---|---|
| v1 | mock-fast | 0.667 | 5.0 ms | 0.00071 |
| v1 | mock-strong | 0.667 | not recorded | 0.00355 |
| v2 | both models | 1.000 | 4.8 ms | not recorded |

Only the cells above were recorded in the run. Blank cells are left as not recorded rather than estimated.

Winner: v2. Promote-winner set `refund-triage` to v2 with audit `eval:<run id>`, and rollback restored v1.
The mock providers are synthetic, so the accuracy and cost figures show the pipeline works. They say
nothing about real models.

**Reference agent** (`scripts/run_refund_agent.py`, against the running gateway):

| Order | Decision | LLM calls | Trace |
|---|---|---|---|
| ORD-201 (₹1,200, 2 days) | refund approved | 4 | session `demo-ord-201-*` |
| ORD-202 (₹8,400, 3 days) | escalated (above the ₹5,000 limit) | 4 | session `demo-ord-202-*` |
| ORD-203 (₹900, 12 days) | refused (outside the 7-day window) | 3 | session `demo-ord-203-*` |

Every session's traces share one `session_id` and are visible in Postgres and the admin console.

## Known limitations

- **Latency** was measured on a shared 2-vCPU sandbox against a mock provider, not on the live server (see Measured results).
- **Cache scale:** there is no vector (HNSW) index. Lookups rank the rows for one team and cache key, and
  expired rows are filtered on read but never deleted.
- **Embeddings are a stand-in:** signed hashing over words and bigrams, 256 dimensions. It catches
  near-duplicates well and paraphrases poorly. The live server uses this default. The sentence-transformers
  model (`CACHE_EMBEDDER=minilm`) is built but not tested on the server.
- **Per-process state:** the "fastest" latency tracker and the circuit breakers live in each gateway
  process. With several gateway replicas each one learns on its own.
- **Budgets** reset monthly in UTC, not on each team's billing calendar.
- **Traces** are stored in one Postgres table with no partitioning or retention job.
- **Shadow traffic (G3)** is built: a sample of non-streaming requests is replayed on a candidate provider in the background, and the admin page reports agreement, latency and replay cost. Streaming requests are not replayed.
- **A/B routing and MCP** are built as bonuses. A/B is a stable per-session split (`AB_VARIANT_PROVIDER`, `AB_VARIANT_PERCENT`). The MCP server (`scripts/mcp_server.py`) exposes chat and health as tools.
- **Deployment:** the live server runs on one AWS EC2 instance (Ubuntu 24.04) behind Caddy, with HTTPS. `DEPLOY.md` has the steps.
- **Docker build:** the images build on the live server. The sandbox proxy blocks the base image registry,
  so the sandbox only validated `docker compose config`.

## What I would do next

1. **Latency:** run several gateway workers per host, cache the key lookup for a few seconds, pipeline the
   Redis calls for each request into one round trip, and use one long-lived trace sender instead of a task
   per request. Then measure against a real provider from the same region.
2. **Cache at scale:** an HNSW index per team, and a periodic delete of expired rows.
3. **Traces at scale:** move to ClickHouse or partition by day, with a retention job.
4. **Online quality metrics:** the shadow report compares word overlap only; a judge model or human labels would give a better signal, and report
   agreement and cost.
5. **Fair fastest routing:** share the latency table through Redis so every replica uses the same data.

## Test access

- Live gateway: `https://tomatogw.duckdns.org` (health: `GET /health`).
- Chat: `POST /v1/chat/completions` with `Authorization: Bearer <team key>`.
- Admin console: `https://tomatogw.duckdns.org/`. Unlock with the viewer token for read-only pages, or the admin token for changes.
- Team keys and tokens are shared privately with reviewers. They are not in this repository.

## Feature status

- **Built and tested:** routing and fallback, circuit breaker, INR budgets and rate limits, guardrails
  (PII, blocked topics, schema repair), prompt registry, evals, traces, admin console, shadow traffic,
  A/B routing, MCP server, refund agent.
- **Partial:** semantic cache (no vector index, stand-in embedder by default).
- **Measured on the sandbox only:** the load test. See Measured results.
- Requirement-by-requirement status: `docs/REQUIREMENTS_AUDIT.md`.

## AI usage log

Claude (Anthropic) drafted much of the code, tests and documentation. The author made the design decisions,
ran the tests, and checked the live deployment. What Claude did and what the author changed is recorded in
`docs/BUILD_LOG.md`.

## Repository layout

```
app/                gateway, routing, limits, guardrails, cache, registry, evals, tracing, agent, admin
app/static/         admin console (single static page)
mock_provider/      deterministic OpenAI-compatible mock for tests and the load test
tests/              pytest suite (155 tests) and tests/smoke.sh (contract smoke test)
scripts/            loadtest.py (G2) and run_refund_agent.py (the reference agent)
deploy/Caddyfile    TLS and reverse proxy
docs/               BUILD_LOG.md, WALKTHROUGH.md, REQUIREMENTS_AUDIT.md, LOAD_TEST_RESULTS.json
DEPLOY.md           step-by-step deployment on a fresh VM
SUBMISSION.md       three-line summary
```
