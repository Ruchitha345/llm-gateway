"""Prompt registry, trace pipeline, the refund agent and the eval runs."""

import json
import uuid

import pytest
import redis.asyncio as redis_async

from app.agent import AgentError, AgentState, RefundAgent, run_tool, validate_arguments
from app.errors import ApiError
from app.eval_runner import run_job
from app.evals import build_report, score_output
from app.golden import REFUND_PROMPT_NAME, REFUND_PROMPT_VARIABLES, golden_refund_cases
from app.registry import render
from app.tracing import TRACE_DLQ, TRACE_STREAM, ensure_group, process_once
from tests.conftest import TEST_REDIS

USER = [{"role": "user", "content": "Say hello."}]


# ---- prompt registry ----------------------------------------------------------------------


def test_render_fills_variables():
    assert (
        render("Up to {{limit}} INR, window {{ window_days }} days.", {"limit": 5000, "window_days": 7})
        == "Up to 5000 INR, window 7 days."
    )


def test_render_refuses_a_missing_variable():
    with pytest.raises(ApiError) as caught:
        render("Up to {{limit}} INR.", {})
    assert caught.value.status == 422 and caught.value.code == "missing_variables"


async def test_promote_and_rollback_change_the_live_version_without_a_deploy(harness):
    registry = harness.services.registry
    name = f"promo-{uuid.uuid4().hex[:8]}"
    v1 = await registry.create_version(name, "v1 text", "alice")
    v2 = await registry.create_version(name, "v2 text", "alice")
    await registry.promote(name, v1, "alice")
    assert (await registry.active(name))[0] == v1
    await registry.promote(name, v2, "bob")
    assert (await registry.active(name))[1] == "v2 text"
    previous = await registry.rollback(name, "carol")
    assert previous == v1
    assert (await registry.active(name))[0] == v1


async def test_registry_audit_records_who_promoted_what(harness):
    registry = harness.services.registry
    name = f"audit-{uuid.uuid4().hex[:8]}"
    v1 = await registry.create_version(name, "a", "dana")
    await registry.promote(name, v1, "dana")
    audit = await registry.audit(name)
    actions = {(row["action"], row["actor"]) for row in audit}
    assert ("create", "dana") in actions and ("promote", "dana") in actions


async def test_promote_refuses_unknown_and_already_live_versions(harness):
    registry = harness.services.registry
    name = f"guard-{uuid.uuid4().hex[:8]}"
    v1 = await registry.create_version(name, "a", "x")
    with pytest.raises(ApiError) as missing:
        await registry.promote(name, 99, "x")
    assert missing.value.status == 404
    await registry.promote(name, v1, "x")
    with pytest.raises(ApiError) as again:
        await registry.promote(name, v1, "x")
    assert again.value.status == 409


async def test_rollback_without_history_is_a_clear_409(harness):
    registry = harness.services.registry
    name = f"nohist-{uuid.uuid4().hex[:8]}"
    v1 = await registry.create_version(name, "a", "x")
    await registry.promote(name, v1, "x")
    with pytest.raises(ApiError) as caught:
        await registry.rollback(name, "x")
    assert caught.value.status == 409


async def test_gateway_serves_the_live_prompt_version_and_records_it(harness):
    _, key = await harness.team()
    registry = harness.services.registry
    assert (await registry.active(REFUND_PROMPT_NAME))[0] == 1  # seeded v1 is live at boot
    body = {
        "model": "auto",
        "messages": [{"role": "user", "content": "Refund ORD-5, 900 INR, 2 days ago."}],
        "prompt": {"name": REFUND_PROMPT_NAME, "variables": REFUND_PROMPT_VARIABLES},
    }
    first = await harness.chat(key, body)
    assert first.headers["x-tomato-prompt-version"] == f"{REFUND_PROMPT_NAME}@v1"
    await registry.promote(REFUND_PROMPT_NAME, 2, "test")
    second = await harness.chat(key, body)
    assert second.headers["x-tomato-prompt-version"] == f"{REFUND_PROMPT_NAME}@v2"
    await registry.rollback(REFUND_PROMPT_NAME, "test")


async def test_gateway_rejects_a_request_with_a_missing_prompt_variable(harness):
    _, key = await harness.team()
    body = {
        "model": "auto",
        "messages": USER,
        "prompt": {"name": REFUND_PROMPT_NAME, "variables": {}},
    }
    response = await harness.chat(key, body)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "missing_variables"


# ---- trace pipeline ----------------------------------------------------------------------


async def _drain(harness):
    client = redis_async.from_url(TEST_REDIS, decode_responses=True)
    await harness.services.tracer.flush()
    await ensure_group(client)
    while await process_once(client, harness.pool, "test-worker", block_ms=50):
        pass
    return client


async def test_trace_is_written_to_postgres_with_the_redacted_preview(harness):
    _, key = await harness.team()
    response = await harness.chat(
        key,
        {
            "model": "auto",
            "messages": [{"role": "user", "content": "My number is 98765 43210 please refund"}],
        },
    )
    trace_id = response.headers["x-tomato-trace-id"]
    client = await _drain(harness)
    row = await harness.pool.fetchrow("SELECT * FROM traces WHERE trace_id = $1", trace_id)
    assert row is not None
    assert row["status"] == 200 and row["provider"] in {"alpha", "beta"}
    assert "98765" not in row["preview"]
    assert "[PHONE_REDACTED]" in row["preview"]
    await client.aclose()


async def test_trace_enqueue_failure_never_fails_the_request(harness, monkeypatch):
    _, key = await harness.team()

    async def broken_xadd(*args, **kwargs):
        raise ConnectionError("redis is down")

    monkeypatch.setattr(harness.services.redis, "xadd", broken_xadd)
    response = await harness.chat(key, {"model": "auto", "messages": USER})
    assert response.status_code == 200
    await harness.services.tracer.flush()


async def test_malformed_trace_goes_to_the_dead_letter_stream(harness):
    client = redis_async.from_url(TEST_REDIS, decode_responses=True)
    await ensure_group(client)
    await client.xadd(TRACE_STREAM, {"data": "{not json"})
    await process_once(client, harness.pool, "test-worker", block_ms=50)
    assert await client.xlen(TRACE_DLQ) == 1
    await client.aclose()


async def test_duplicate_trace_delivery_is_idempotent(harness):
    client = redis_async.from_url(TEST_REDIS, decode_responses=True)
    await ensure_group(client)
    trace = {
        "trace_id": "dup-1",
        "team_id": "t",
        "status": 200,
        "latency_ms": 1,
        "cache_hit": False,
        "created_at": "2026-12-26T10:00:00+00:00",
        "preview": "x",
    }
    await client.xadd(TRACE_STREAM, {"data": json.dumps(trace)})
    await client.xadd(TRACE_STREAM, {"data": json.dumps(trace)})
    await process_once(client, harness.pool, "test-worker", block_ms=50)
    count = await harness.pool.fetchval("SELECT COUNT(*) FROM traces WHERE trace_id = 'dup-1'")
    assert count == 1
    await client.aclose()


# ---- refund agent ------------------------------------------------------------------------


class RecordingTransport:
    """Wraps the ASGI transport and records every host the agent contacts."""

    def __init__(self, inner):
        self.inner = inner
        self.hosts = []

    async def handle_async_request(self, request):
        self.hosts.append(request.url.host)
        return await self.inner.handle_async_request(request)

    async def aclose(self):
        await self.inner.aclose()


async def _agent(harness, **kwargs):
    import httpx

    _, key = await harness.team(policy="cheapest")
    transport = RecordingTransport(httpx.ASGITransport(app=harness.app))
    agent = RefundAgent(base_url="http://gateway.test", api_key=key, transport=transport, **kwargs)
    return agent, transport


async def test_agent_refunds_a_small_in_window_order(harness):
    agent, _ = await _agent(harness)
    answer = await agent.resolve("Please refund ORD-201, it arrived broken.", session_id="sess-refund")
    assert answer
    assert len(agent.state.refunds) == 1
    assert list(agent.state.refunds.values())[0]["order_id"] == "ORD-201"
    await agent.aclose()


async def test_agent_escalates_an_order_above_the_auto_approve_limit(harness):
    agent, _ = await _agent(harness)
    await agent.resolve("Refund ORD-202, the item was damaged.", session_id="sess-escalate")
    assert agent.state.refunds == {}
    assert len(agent.state.escalations) == 1
    await agent.aclose()


async def test_agent_refuses_an_order_outside_the_delivery_window(harness):
    agent, _ = await _agent(harness)
    await agent.resolve("Refund ORD-203 please.", session_id="sess-window")
    assert agent.state.refunds == {} and agent.state.escalations == []
    await agent.aclose()


async def test_agent_only_talks_to_the_gateway_base_url(harness):
    agent, transport = await _agent(harness)
    await agent.resolve("Refund ORD-201.", session_id="sess-hosts")
    assert transport.hosts and set(transport.hosts) == {"gateway.test"}
    await agent.aclose()


async def test_agent_traces_share_the_session_id(harness):
    agent, _ = await _agent(harness)
    await agent.resolve("Refund ORD-201.", session_id="sess-traced")
    await harness.services.tracer.flush()
    client = redis_async.from_url(TEST_REDIS, decode_responses=True)
    entries = await client.xrange(TRACE_STREAM)
    sessions = [json.loads(fields["data"])["session_id"] for _, fields in entries]
    assert sessions.count("sess-traced") >= 3
    await client.aclose()
    await agent.aclose()


async def test_agent_gives_up_after_max_steps(harness):
    agent, _ = await _agent(harness, max_steps=1)
    with pytest.raises(AgentError):
        await agent.resolve("Refund ORD-201.", session_id="sess-steps")
    await agent.aclose()


def test_tool_arguments_are_validated_before_they_run():
    assert (
        validate_arguments(
            "issue_refund", {"order_id": "ORD-1", "amount_inr": 100, "idempotency_key": "refund-1"}
        )
        is None
    )
    assert (
        validate_arguments(
            "issue_refund", {"order_id": "bad", "amount_inr": 100, "idempotency_key": "refund-1"}
        )
        is not None
    )
    assert validate_arguments("issue_refund", {"order_id": "ORD-1"}) is not None
    assert validate_arguments("drop_table", {}) is not None


def test_refund_is_idempotent_for_the_same_key():
    state = AgentState()
    first = run_tool(
        "issue_refund", {"order_id": "ORD-201", "amount_inr": 1200, "idempotency_key": "k-1"}, state
    )
    second = run_tool(
        "issue_refund", {"order_id": "ORD-201", "amount_inr": 1200, "idempotency_key": "k-1"}, state
    )
    assert first["refund_id"] == second["refund_id"]
    assert second["idempotent_replay"] is True
    assert len(state.refunds) == 1


def test_refund_refuses_an_amount_that_does_not_match_the_order():
    state = AgentState()
    result = run_tool(
        "issue_refund", {"order_id": "ORD-201", "amount_inr": 999, "idempotency_key": "k-2"}, state
    )
    assert "error" in result and state.refunds == {}


# ---- eval runs ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "expected, output, ok",
    [
        ({"mode": "exact", "value": "yes"}, " yes ", True),
        ({"mode": "contains", "value": "refund"}, "We will issue a Refund today", True),
        ({"mode": "regex", "value": r"ORD-\d+"}, "order ORD-99 approved", True),
        (
            {"mode": "json_field", "path": "decision", "value": "approve"},
            '{"decision": "approve"}',
            True,
        ),
        (
            {"mode": "json_field", "path": "decision", "value": "approve"},
            '{"decision": "reject"}',
            False,
        ),
        ({"mode": "json_field", "path": "decision", "value": "approve"}, "not json", False),
    ],
)
def test_match_modes(expected, output, ok):
    assert score_output(expected, output) is ok


def test_report_picks_the_version_with_higher_accuracy():
    results = []
    for model in ("m1", "m2"):
        for i in range(10):
            results.append(
                {"version": 1, "model": model, "correct": i < 6, "latency_ms": 10, "cost_inr": 0.01}
            )
            results.append(
                {
                    "version": 2,
                    "model": model,
                    "correct": i < 9,
                    "latency_ms": 12,
                    "cost_inr": 0.012,
                }
            )
    report = build_report(results)
    assert report["winner"]["version"] == 2
    assert len(report["cells"]) == 4


async def test_eval_run_through_the_gateway_finds_the_better_prompt(harness):
    import httpx

    _, key = await harness.team(policy="cheapest")
    transport = httpx.ASGITransport(app=harness.app)
    client = httpx.AsyncClient(
        transport=transport,
        base_url="http://gateway.test",
        headers={"authorization": f"Bearer {key}"},
    )
    job = {
        "run_id": "run_test",
        "prompt_name": REFUND_PROMPT_NAME,
        "versions": [1, 2],
        "models": ["mock-strong", "mock-fast"],
        "variables": REFUND_PROMPT_VARIABLES,
        "dataset": "refund-golden",
    }
    report = await run_job(job, client)
    await client.aclose()
    cells = {(c["version"], c["model"]): c for c in report["cells"]}
    assert len(golden_refund_cases()) == 15
    assert cells[(2, "mock-strong")]["accuracy"] == 1.0
    assert cells[(1, "mock-strong")]["accuracy"] < 1.0  # v1 has no delivery-window rule
    assert report["winner"]["version"] == 2
    assert all(r["error"] is None for r in report["results"])


async def test_a_failed_batch_dead_letters_each_entry_once(harness):
    import asyncpg

    from app.tracing import handle_entries

    class BrokenPool:
        async def executemany(self, *_args, **_kwargs):
            raise asyncpg.PostgresError("disk full")

    client = redis_async.from_url(TEST_REDIS, decode_responses=True)
    await client.delete(TRACE_DLQ)
    good = {
        "trace_id": "dlq-ok",
        "team_id": "t",
        "status": 200,
        "latency_ms": 1,
        "cache_hit": False,
        "created_at": "2026-12-26T10:00:00+00:00",
        "preview": "x",
    }
    entries = [
        ("1-0", {"data": json.dumps(good)}),
        ("2-0", {"data": "{not json"}),
    ]
    await handle_entries(client, BrokenPool(), entries)
    assert await client.xlen(TRACE_DLQ) == 2  # one malformed, one failed-write; no duplicates
    await client.delete(TRACE_DLQ)
    await client.aclose()


def test_a_version_with_errored_cases_cannot_win_the_comparison():
    from app.evals import build_report

    results = []
    for case in range(4):
        results.append(
            {
                "version": 1,
                "model": "m",
                "case_id": case,
                "correct": False,
                "latency_ms": 2,
                "cost_inr": 0.0,
                "error": "http 422",
            }
        )
        results.append(
            {
                "version": 2,
                "model": "m",
                "case_id": case,
                "correct": True,
                "latency_ms": 9,
                "cost_inr": 0.01,
                "error": None,
            }
        )
    report = build_report(results)
    assert report["winner"]["version"] == 2
    assert report["errored_cases"] == 4


def test_a_run_where_every_case_errored_has_no_winner():
    from app.evals import build_report

    results = [
        {
            "version": v,
            "model": "m",
            "case_id": 0,
            "correct": False,
            "latency_ms": 1,
            "cost_inr": 0.0,
            "error": "http 500",
        }
        for v in (1, 2)
    ]
    report = build_report(results)
    assert report["winner"] is None
    assert report["errored_cases"] == 2


async def test_refund_runs_are_queued_with_the_prompts_own_variables(harness):
    from app.eval_runner import JOB_QUEUE
    from tests.conftest import ADMIN_TOKEN

    response = await harness.client.post(
        "/api/admin/evals/runs",
        headers={"x-admin-token": ADMIN_TOKEN},
        json={"versions": [1, 2], "models": ["mock-strong"]},
    )
    assert response.status_code == 200
    client = redis_async.from_url(TEST_REDIS, decode_responses=True)
    queued = [json.loads(item) for item in await client.lrange(JOB_QUEUE, 0, -1)]
    await client.aclose()
    job = next(j for j in queued if j["run_id"] == response.json()["run_id"])
    assert job["variables"] == {"limit": 5000, "window_days": 7}
