# Architecture

Tomato is an OpenAI-compatible gateway in front of two LLM providers, with a control plane, async tracing,
background evals and a refund agent that calls models only through the gateway.

## Components

| Component | Role | Notes |
|---|---|---|
| Caddy | TLS termination, reverse proxy | Ports 80 and 443 |
| Gateway (FastAPI) | Data plane: `/v1/chat/completions`, routing, fallback, guardrails, cache, budgets | Hot path; stateless except per-process breakers and latency tracker |
| Admin console | Single static page at `/`, calls `/api/admin/*` | Unlocked with `ADMIN_TOKEN` or a read-only `VIEWER_TOKEN` |
| Postgres + pgvector | Control plane, prompts, traces, eval runs, semantic cache | Pool size set by `DB_POOL_MAX` |
| Redis | Rate limits, budget reservations, provider kill switches, trace stream, eval queue | Lua scripts keep limit checks atomic |
| trace-worker | Reads the trace stream, writes traces in batches | Failed batches go to a dead-letter stream |
| eval-worker | Runs golden cases through the gateway and writes the report | Optional `evals` profile |
| Refund agent | Refund tools on a mock orders database | Calls only the gateway base URL |

## Request flow

```
client ──► Caddy (TLS) ──► gateway ──► provider alpha (Claude) / provider beta (Groq)
                             │   ▲
                             │   └── admin console (/api/admin/*)
                             ├──► Postgres + pgvector
                             ├──► Redis (limits, reservations, kill switches, trace stream)
                             └──► trace-worker ──► Postgres (batched inserts)
eval-worker ──► gateway ──► Postgres (eval report)
refund agent ──► gateway ──► providers
```

Hot path, in order: per-key rate limit → body validation → prompt render → guardrails (blocked topics,
PII redaction) → cache lookup → route and fail over → budget reserve and reconcile → response.

The request is complete when the provider's response, or its first streamed byte, is sent. Trace writes are
fire-and-forget with a 0.5 s timeout and never fail the request. Cache writes are best effort.

## Data model

- **Teams:** name, rate limit, monthly INR budget, token budget, blocked topics, routing policy.
- **API keys:** stored as hashes only. The plain key is shown once at creation.
- **Prompts:** template versions with variables, the live version per prompt, and an audit row for each
  promote and rollback.
- **Traces:** one row per request with route, provider, tokens, INR cost, latency, cache hit, fallbacks and
  prompt version.
- **Eval runs:** golden-set results per prompt version and model.
- **Cache entries:** embedding, response and entity fingerprint, keyed by team and request key.
- **Shadow runs:** replayed candidate answers with agreement scores and replay cost.
- **Redis:** per-key rate windows, budget reservations, provider kill switches, the trace stream
  (`tomato:traces`) and its dead-letter stream, and the eval job queue.

## Routing, fallback and the breaker

- Policies: `cheapest`, `fastest`, `best`, or a pinned model. `model: "auto"` uses the team's policy.
- Retries use full-jitter backoff and honour `Retry-After`. Then the gateway falls back to the next
  provider. Fallback happens only before the first streamed byte.
- Each provider has a rolling 30 s window. The breaker opens when the window has enough results and the
  failure rate is high. It half-opens after a cooldown and admits one probe. The probe closes or reopens it.
- Chaos-header failures never reach the breaker, so a test cannot take a provider down for everyone.

## Budgets and limits

- Each request reserves its worst-case cost before the provider call, then reconciles to the provider's
  reported usage.
- Rate limits fail open if Redis is down. Budgets fail closed with `503 budget_unavailable`.

## Cache safety

A hit needs the same team, model, system prompt, tools, temperature, response format and prompt version,
a similarity above `CACHE_THRESHOLD`, and a matching entity fingerprint (numbers, IDs and dates). Requests
with tools, streams, errors or `Cache-Control: no-cache` are never cached.

## Trade-offs

- **Single host:** one EC2 instance keeps the deployment simple and cheap. It is also one failure domain.
- **Postgres for traces:** simple to query, but no partitioning or retention job yet.
- **Hash embeddings by default:** they run offline with no model download. They catch near-duplicates but
  paraphrases poorly. The sentence-transformers model is available but not tested on the server.
- **Per-process state:** breakers and the fastest-route latency table live in each process, so several
  replicas would learn separately.
- **Monthly budgets in UTC:** not each team's billing calendar.

## What breaks first at 10x traffic

1. The Postgres connection pool per gateway process (`DB_POOL_MAX`), then the database itself.
2. The single host's CPU, since TLS, JSON handling and the event loop all share it.
3. The trace stream backlog, which the trace worker must drain faster than it fills (`TRACE_STREAM_MAXLEN`).
4. Cache lookups, which scan rows for one team and key because there is no vector index.

The README's "What I would do next" section lists the fixes in order.
