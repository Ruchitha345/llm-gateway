Tomato AI Platform is an OpenAI-compatible gateway that routes across providers, with fallbacks, circuit breakers, INR budgets, a semantic cache, PII guardrails, a versioned prompt registry, evals and traces.
A refund agent runs on top of it and only calls models through the gateway. The repo ships with 155 passing tests and a smoke test.
Added in this round: shadow traffic (background replays with an agreement report), A/B routing with a stable per-session split, an MCP server that exposes the gateway as a tool, and an in-memory key cache.
Load test: gateway overhead p95 measured at 47.86, 46.99 and 45.23 ms over three runs on a shared 2-vCPU sandbox, against a 50 ms target. Not a production figure.
Open items: the semantic cache uses an offline stand-in embedder by default (a local MiniLM model is available as an option but was not run here), and the real-provider tool-call and Hindi PII checks are run on the operator's machine.
