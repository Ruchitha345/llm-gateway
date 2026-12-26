Tomato AI Platform is an OpenAI-compatible gateway that routes across providers, with fallbacks, circuit breakers, INR budgets, a semantic cache, PII guardrails, a versioned prompt registry, evals and traces.
A refund agent runs on top of it and only calls models through the gateway, and the repo ships with 140 passing tests and a smoke test.
Known gaps: the 50 ms gateway overhead target was measured but not met on a shared sandbox, and shadow traffic, A/B routing and the MCP server are not built.
