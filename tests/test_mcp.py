"""The MCP bridge: protocol replies and tool calls, with the gateway replaced by a fake transport."""

import httpx

from scripts.mcp_server import handle


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_initialize_and_tools_list():
    client = _client(lambda request: httpx.Response(500))
    init = handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, client)
    assert init["result"]["serverInfo"]["name"] == "tomato-gateway"
    tools = handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, client)
    assert [t["name"] for t in tools["result"]["tools"]] == ["tomato_chat", "tomato_health"]


def test_notifications_get_no_reply():
    client = _client(lambda request: httpx.Response(500))
    assert handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, client) is None


def test_chat_tool_returns_reply_and_headers(monkeypatch):
    monkeypatch.setenv("TOMATO_KEY", "tk_test")
    monkeypatch.setenv("TOMATO_URL", "http://gateway.test")

    def handler(request):
        assert request.headers["authorization"] == "Bearer tk_test"
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": "Yes, within 7 days."}}]},
            headers={"x-tomato-provider": "beta", "x-tomato-cost-inr": "0.000100", "x-tomato-cache": "MISS"},
        )

    call = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "tomato_chat", "arguments": {"message": "Can I return it?"}},
    }
    reply = handle(call, _client(handler))
    text = reply["result"]["content"][0]["text"]
    assert "Yes, within 7 days." in text and "provider=beta" in text
    assert reply["result"]["isError"] is False


def test_unknown_method_is_an_error():
    reply = handle(
        {"jsonrpc": "2.0", "id": 4, "method": "resources/list"}, _client(lambda r: httpx.Response(500))
    )
    assert reply["error"]["code"] == -32601
