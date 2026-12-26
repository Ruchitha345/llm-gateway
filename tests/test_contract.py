"""The public contract: OpenAI compatibility, streaming, tool calls, auth, error bodies and the eval hooks."""

import json

import pytest

from tests.conftest import ADMIN_TOKEN

USER = [{"role": "user", "content": "Say hello."}]


async def test_chat_completion_has_openai_shape(harness):
    _, key = await harness.team()
    response = await harness.chat(key, {"model": "auto", "messages": USER})
    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["role"] == "assistant"
    assert body["usage"]["prompt_tokens"] > 0
    assert response.headers["x-tomato-provider"] in {"alpha", "beta"}
    assert response.headers["x-tomato-cost-inr"] != ""


async def test_stream_passes_sse_through_and_ends_with_done(harness):
    _, key = await harness.team()
    response = await harness.chat(key, {"model": "auto", "stream": True, "messages": USER})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert b"data: [DONE]" in response.content
    assert b'"delta"' in response.content


async def test_stream_requests_usage_from_provider(harness):
    _, key = await harness.team()
    response = await harness.chat(key, {"model": "auto", "stream": True, "messages": USER})
    usage_events = [line for line in response.text.splitlines() if '"usage"' in line]
    assert usage_events, "the provider should have been asked for include_usage"


async def test_tool_calls_pass_through_non_stream(harness):
    _, key = await harness.team()
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_order",
                "description": "x",
                "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}}},
            },
        }
    ]
    body = {
        "model": "auto",
        "tools": tools,
        "messages": [{"role": "user", "content": "Refund ORD-201"}],
    }
    response = await harness.chat(key, body)
    message = response.json()["choices"][0]["message"]
    assert response.status_code == 200
    assert message["tool_calls"][0]["function"]["name"] == "get_order"
    assert json.loads(message["tool_calls"][0]["function"]["arguments"]) == {"order_id": "ORD-201"}


async def test_tool_calls_pass_through_stream(harness):
    _, key = await harness.team()
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_order",
                "description": "x",
                "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}}},
            },
        }
    ]
    body = {
        "model": "auto",
        "stream": True,
        "tools": tools,
        "messages": [{"role": "user", "content": "Refund ORD-201"}],
    }
    response = await harness.chat(key, body)
    assert b"get_order" in response.content
    assert b"[DONE]" in response.content


async def test_unknown_model_routes_by_policy(harness):
    _, key = await harness.team(policy="best")
    response = await harness.chat(key, {"model": "some-model-we-dont-know", "messages": USER})
    assert response.status_code == 200
    assert response.headers["x-tomato-provider"] == "alpha"  # best quality is alpha in the test config


async def test_known_model_pins_its_provider(harness):
    _, key = await harness.team(policy="cheapest")
    response = await harness.chat(key, {"model": "mock-strong", "messages": USER})
    assert response.headers["x-tomato-provider"] == "alpha"


@pytest.mark.parametrize(
    "raw, code",
    [
        (b"", "empty_body"),
        (b"{not json", "invalid_json"),
        (b"[]", "invalid_body"),
        (b'{"model": "auto"}', "missing_messages"),
        (b'{"messages": []}', "missing_messages"),
        (b'{"messages": [{"content": "no role"}]}', "invalid_message"),
        (b'{"messages": [{"role": "user", "content": "x"}], "stream": "yes"}', "invalid_stream"),
        (
            b'{"messages": [{"role": "user", "content": "x"}], "max_tokens": 0}',
            "invalid_max_tokens",
        ),
        (
            b'{"messages": [{"role": "user", "content": "x"}], "response_format": {"type": "text"}}',
            "unsupported_response_format",
        ),
    ],
)
async def test_malformed_bodies_get_openai_style_400s(harness, raw, code):
    _, key = await harness.team()
    response = await harness.client.post(
        "/v1/chat/completions",
        content=raw,
        headers={"authorization": f"Bearer {key}", "content-type": "application/json"},
    )
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == code
    assert set(error) >= {"message", "type", "code", "param"}


async def test_oversized_body_is_refused_with_413(make_harness):
    harness = await make_harness(MAX_BODY_BYTES="1000")
    _, key = await harness.team()
    big = {"messages": [{"role": "user", "content": "x" * 5000}]}
    response = await harness.chat(key, big)
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "body_too_large"


async def test_missing_key_is_401(harness):
    response = await harness.client.post("/v1/chat/completions", json={"messages": USER})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "missing_api_key"


async def test_wrong_key_is_401(harness):
    response = await harness.chat("tk_not_a_real_key", {"messages": USER})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"


async def test_keys_are_stored_only_as_hashes(harness):
    _, key = await harness.team()
    stored = await harness.pool.fetch("SELECT key_hash FROM api_keys")
    assert key not in {row["key_hash"] for row in stored}
    assert all(len(row["key_hash"]) == 64 for row in stored)


async def test_constant_time_compare_helper_matches_equality():
    from app.auth import digests_equal, hash_key

    digest = hash_key("tk_abc")
    assert digests_equal(digest, hash_key("tk_abc"))
    assert not digests_equal(digest, hash_key("tk_abd"))


async def test_eval_hooks_create_team_and_list_exact_provider_names(harness):
    response = await harness.client.post(
        "/api/eval/team", json={"rpm": 100, "budget_inr": 20, "blocked_topics": ["gambling"]}
    )
    assert response.status_code == 200
    key = response.json()["api_key"]
    assert key.startswith("tk_")
    assert (await harness.chat(key, {"messages": USER})).status_code == 200
    providers = await harness.client.get("/api/eval/providers")
    assert providers.json() == {"providers": ["alpha", "beta"]}


async def test_eval_hooks_are_absent_without_the_flag(make_harness):
    harness = await make_harness(EVAL_HOOKS="0")
    assert (await harness.client.post("/api/eval/team", json={})).status_code == 404
    assert (await harness.client.get("/api/eval/providers")).status_code == 404


async def test_health_ready_and_console_respond(harness):
    assert (await harness.client.get("/health")).json() == {"status": "ok"}
    ready = await harness.client.get("/ready")
    assert ready.status_code == 200 and ready.json()["ready"] is True
    console = await harness.client.get("/")
    assert console.status_code == 200 and "Tomato AI Platform" in console.text


async def test_admin_routes_need_the_admin_token(harness):
    assert (await harness.client.get("/api/admin/teams")).status_code == 401
    wrong = await harness.client.get("/api/admin/teams", headers={"x-admin-token": "nope"})
    assert wrong.status_code == 401
    right = await harness.client.get("/api/admin/teams", headers={"x-admin-token": ADMIN_TOKEN})
    assert right.status_code == 200


async def test_self_test_is_all_green_on_a_healthy_deployment(harness):
    response = await harness.client.post("/api/admin/self-test", headers={"x-admin-token": ADMIN_TOKEN})
    checks = response.json()["checks"]
    failed = [c for c in checks if c["status"] == "fail"]
    assert failed == [], failed
    assert any(c["name"].startswith("chaos") and c["status"] == "pass" for c in checks)


async def test_eval_team_hook_validates_its_input(make_harness):
    harness = await make_harness()
    bad_bodies = [
        b"{not json",
        b"[1, 2]",
        b'{"rpm": "fast"}',
        b'{"rpm": 0}',
        b'{"budget_inr": -5}',
        b'{"budget_inr": true}',
        b'{"blocked_topics": "refund"}',
        b'{"blocked_topics": [1]}',
    ]
    for body in bad_bodies:
        response = await harness.client.post(
            "/api/eval/team", content=body, headers={"content-type": "application/json"}
        )
        assert response.status_code == 400, body
        assert response.json()["error"]["code"] in {
            "invalid_json",
            "invalid_body",
            "invalid_rpm",
            "invalid_budget",
            "invalid_blocked_topics",
        }


async def test_eval_team_hook_accepts_an_empty_body_and_full_settings(make_harness):
    harness = await make_harness()
    empty = await harness.client.post("/api/eval/team")
    assert empty.status_code == 200 and empty.json()["api_key"].startswith("tk_")
    full = await harness.client.post(
        "/api/eval/team",
        json={"rpm": 5, "budget_inr": 2.5, "blocked_topics": ["crypto"]},
    )
    assert full.status_code == 200 and full.json()["api_key"].startswith("tk_")


DECISION_SCHEMA = {
    "type": "object",
    "required": ["decision", "reason"],
    "properties": {
        "decision": {"enum": ["approve", "reject", "escalate"]},
        "reason": {"type": "string"},
    },
    "additionalProperties": False,
}


def _schema_body() -> dict:
    return {
        "model": "auto",
        "messages": [{"role": "user", "content": "Refund ORD-201 of 1200 INR, delivered 2 days ago."}],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "decision", "schema": DECISION_SCHEMA},
        },
    }


async def test_schema_output_is_repaired_once_when_the_first_reply_is_invalid(harness):
    from tests.conftest import set_mock

    _, key = await harness.team(policy="cheapest")
    set_mock(harness.mock_url, "bad_content", count=1)  # first reply is prose, the repair reply is JSON
    response = await harness.chat(key, _schema_body())
    assert response.status_code == 200
    decision = json.loads(response.json()["choices"][0]["message"]["content"])
    assert decision["decision"] in {"approve", "reject", "escalate"}


async def test_schema_output_fails_clearly_when_the_single_repair_also_fails(harness):
    from tests.conftest import set_mock

    _, key = await harness.team(policy="cheapest")
    set_mock(harness.mock_url, "bad_content", count=2)  # both replies are prose: no second repair is allowed
    response = await harness.chat(key, _schema_body())
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "schema_validation_failed"
