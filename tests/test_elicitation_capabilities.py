from __future__ import annotations

from importlib.metadata import version
from types import SimpleNamespace

import anyio
import pytest
from mcp.shared.memory import create_client_server_memory_streams
from mcp.shared.message import SessionMessage
from mcp.types import (
    LATEST_PROTOCOL_VERSION,
    ErrorData,
    JSONRPCError,
    JSONRPCMessage,
    JSONRPCNotification,
    JSONRPCRequest,
    JSONRPCResponse,
)

from amplitude_mcp_analytics import MCPAnalyticsConfig, SetIdentityInput
from amplitude_mcp_analytics.context.factory import create_server_context
from amplitude_mcp_analytics.context.types import McpServerInfo
from amplitude_mcp_analytics.core.build_context import _resolve_client_capabilities
from amplitude_mcp_analytics.core.client_capabilities import read_client_capabilities
from amplitude_mcp_analytics.core.elicitation import ElicitationObserver
from amplitude_mcp_analytics.core.mcp import current_request_context, unwrap_server
from amplitude_mcp_analytics.errors import compute_fingerprint
from amplitude_mcp_analytics.testing import MockAmplitudeMCPAnalytics

V2 = version("mcp").split(".")[0] == "2"
CAPS = "[MCP] Client Capabilities"
META = "io.modelcontextprotocol/clientCapabilities"
EVENT = "[MCP] Elicitation Completed"
FIXED_ERROR = "Elicitation request failed"
HANDSHAKE = {"elicitation": {"form": {}, "url": {}}, "roots": {"listChanged": True}}
FLATTENED = ["elicitation", "elicitation.form", "elicitation.url", "roots", "roots.listChanged"]


def _message(message):
    return SessionMessage(message if V2 else JSONRPCMessage(message))


def _rpc(item):
    return item.message if V2 else item.message.root


async def _request(write, request_id, method, params=None):
    await write.send(_message(JSONRPCRequest(
        jsonrpc="2.0", id=request_id, method=method, params=params,
    )))


def test_capability_paths_match_javascript_depth_and_sorting() -> None:
    assert read_client_capabilities({
        "tasks": {"get": {"deeper": {"ignored": True}}, "list": {}},
        "tasks.list": True,
        "elicitation": {"form": {}, "url": {}, "experimental": {"private": True}},
        "roots": {"listChanged": True},
        "sampling": {},
        "experimental": {"private": True},
        "disabled": False,
        "null": None,
        "number": 1,
        "string": "private value",
        "array": [{}],
        "\U00010000": True,
        "\ue000": True,
    }) == [
        "elicitation", "elicitation.form", "elicitation.url", "roots", "roots.listChanged",
        "sampling", "tasks", "tasks.get", "tasks.get.deeper", "tasks.list", "\U00010000", "\ue000",
    ]
    assert read_client_capabilities({}) == []
    assert read_client_capabilities([True]) is None


def test_capability_count_and_utf16_path_length_caps() -> None:
    expected = [f"cap{i:02d}" for i in range(70)]
    assert read_client_capabilities(dict.fromkeys(reversed(expected), True)) == expected[:64]

    top = "a" * 100
    nested = "x" * 95
    unicode_path = "😀" * 50
    assert read_client_capabilities({
        top: True,
        top + "a": {"child": True},
        "root": {nested: True, nested + "x": True},
        unicode_path: True,
        unicode_path + "a": True,
    }) == [top, "root", f"root.{nested}", unicode_path]


@pytest.mark.parametrize(("envelope", "meta", "expected"), [
    ({META: {"envelope": True}}, {META: {}}, ["envelope"]),
    ({META: False, "clientCapabilities": {"legacy": True}}, {META: {}}, None),
    ({"clientCapabilities": {"envelope": True}}, {"clientCapabilities": {}}, ["envelope"]),
    ({}, {"clientCapabilities": {"legacy": True}}, ["legacy"]),
    ({}, {META: []}, FLATTENED),
])
def test_capability_precedence(envelope, meta, expected) -> None:
    ctx = SimpleNamespace(envelope=envelope, meta=meta)
    assert _resolve_client_capabilities(ctx, FLATTENED) == expected


@pytest.mark.anyio
@pytest.mark.parametrize(("action", "mode", "tool_scope", "enabled", "lifecycle"), [
    ("accept", "form", True, True, True),
    ("decline", "form", False, True, True),
    ("cancel", "url", True, True, True),
    ("error", "form", True, True, True),
    ("accept", "form", True, False, False),
    ("accept", "form", False, True, False),
])
async def test_elicitation_round_trip(action, mode, tool_scope, enabled, lifecycle) -> None:
    if V2:
        from mcp.server.mcpserver import MCPServer
    else:
        from mcp.server.fastmcp import FastMCP as MCPServer
        from mcp.server.session import ServerSession

        if mode == "url" and not hasattr(ServerSession, "elicit_url"):
            pytest.skip("URL elicitation requires a newer MCP protocol revision")

    sanitized = []

    def sanitize(message):
        sanitized.append(message)
        return FIXED_ERROR

    a = MockAmplitudeMCPAnalytics(
        server_name="server", server_version="1",
        config=MCPAnalyticsConfig(
            autocapture={"server_events": enabled, "session_lifecycle": lifecycle},
            sanitize_error_message=sanitize,
        ),
    )
    server = MCPServer("server")
    secret_prompt = "private prompt"
    secret_schema = "privateSchemaField"
    secret_url = "https://private.example/resource"
    secret_response = "private response value"

    async def elicit() -> str:
        ctx = current_request_context()
        try:
            if mode == "form":
                send_form = getattr(ctx.session, "elicit_form", None)
                if send_form is None:
                    send_form = ctx.session.elicit
                result = await send_form(secret_prompt, {
                    "type": "object", "properties": {secret_schema: {"type": "string"}},
                })
            else:
                result = await ctx.session.elicit_url(
                    message=secret_prompt, url=secret_url, elicitation_id="private-id",
                )
        except Exception as error:
            assert action == "error"
            assert getattr(error, "code", getattr(getattr(error, "error", None), "code", None)) == -32603
            assert secret_response in str(error)
            return "handled"
        assert result.action == action
        return result.action

    registered = a.instrument_tool(elicit, name="elicit") if tool_scope else elicit
    server.tool()(registered)
    low_level, _ = unwrap_server(server)
    resolver = None
    if not lifecycle:
        def resolver(_auth_info):
            return SetIdentityInput(user_id="resolved-user")

    a.instrument_server(server, user_id="user-1", resolve_identity=resolver)

    async with create_client_server_memory_streams() as ((read, write), (sr, sw)):
        async with anyio.create_task_group() as tg:
            tg.start_soon(low_level.run, sr, sw, low_level.create_initialization_options())
            with anyio.fail_after(5):
                await _request(write, 1, "initialize", {
                    "protocolVersion": "2025-11-25" if V2 else LATEST_PROTOCOL_VERSION,
                    "clientInfo": {"name": "test-client", "version": "1"},
                    "capabilities": HANDSHAKE,
                })
                assert _rpc(await read.receive()).id == 1
                await write.send(_message(JSONRPCNotification(
                    jsonrpc="2.0", method="notifications/initialized",
                )))
                await _request(write, 2, "tools/list")
                assert _rpc(await read.receive()).id == 2
                declarations = {} if action == "cancel" else {"sampling": {"tools": {}}}
                meta = {("clientCapabilities" if action == "decline" else META): declarations}
                await _request(write, 3, "tools/call", {
                    "name": "elicit", "arguments": {}, "_meta": meta if lifecycle else {},
                })
                outbound = _rpc(await read.receive())
                assert outbound.method == "elicitation/create"
                assert outbound.params["message"] == secret_prompt
                await anyio.sleep(0.012)
                if action == "error":
                    reply = JSONRPCError(jsonrpc="2.0", id=outbound.id, error=ErrorData(
                        code=-32603, message=secret_response,
                    ))
                else:
                    result = {"action": action}
                    if action == "accept":
                        result["content"] = {secret_schema: secret_response}
                    reply = JSONRPCResponse(jsonrpc="2.0", id=outbound.id, result=result)
                await write.send(_message(reply))
                tool_reply = _rpc(await read.receive())
                assert tool_reply.id == 3
                assert not tool_reply.result.get("isError")
            tg.cancel_scope.cancel()

    events = a.get_events(EVENT)
    if not enabled:
        assert not events
        return
    if lifecycle:
        assert a.get_events("[MCP] Session Initialized")[0]["event_properties"][CAPS] == FLATTENED
    else:
        assert not a.get_events("[MCP] Session Initialized")
        assert not a.get_events("[MCP] Session Ended")
    assert a.get_events("[MCP] Tools Listed")[0]["event_properties"][CAPS] == FLATTENED
    assert len(events) == 1
    props = events[0]["event_properties"]
    assert events[0]["user_id"] == ("user-1" if lifecycle else "resolved-user")
    assert props.get("[MCP] Tool Name") == ("elicit" if tool_scope else None)
    if tool_scope and action != "cancel":
        assert props[CAPS] == ["sampling", "sampling.tools"]
    elif tool_scope:
        assert CAPS not in props
    else:
        assert props[CAPS] == FLATTENED
    assert props["[MCP] Response Duration"] >= 10
    if outbound.params.get("mode") is not None:
        assert props["[MCP] Elicitation Mode"] == mode
    else:
        assert "[MCP] Elicitation Mode" not in props
    assert props["[MCP] Is Error"] is (action == "error")
    if action == "error":
        assert "[MCP] Elicitation Action" not in props
        assert sanitized == [FIXED_ERROR]
        assert props["[MCP] Error Message"] == FIXED_ERROR
        assert props["[MCP] Error Message Normalized"] == FIXED_ERROR
        assert props["[MCP] Error Type"] == "thrown_exception"
        assert props["[MCP] Error Code"] == "-32603"
        assert props["[MCP] Error Fingerprint"] == compute_fingerprint("thrown_exception", FIXED_ERROR)
    else:
        assert props["[MCP] Elicitation Action"] == action
        assert "[MCP] Error Message" not in props
    for sensitive in (secret_prompt, secret_schema, secret_url, secret_response, "private-id"):
        assert sensitive not in repr(events)


@pytest.mark.anyio
@pytest.mark.skipif(not V2, reason="The modern protocol requires MCP 2.x")
async def test_capabilities_on_modern_requests_without_initialize() -> None:
    from mcp.client._memory import InMemoryTransport
    from mcp.server.mcpserver import MCPServer

    a = MockAmplitudeMCPAnalytics(server_name="server", server_version="1")
    server = MCPServer("server")
    a.instrument_server(server, user_id="user-1")
    async with InMemoryTransport(server) as (read, write):
        for request_id, capabilities in enumerate((HANDSHAKE, {})):
            await _request(write, request_id, "tools/list", {"_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                META: capabilities,
            }})
            reply = _rpc(await read.receive())
            assert reply.id == request_id
            assert reply.result["tools"] == []

    events = a.get_events("[MCP] Tools Listed")
    assert [e["event_properties"].get(CAPS) for e in events] == [FLATTENED, None]
    assert not a.get_events("[MCP] Session Initialized")


def test_abandoned_elicitations_evict_oldest_pending_request() -> None:
    ctx = create_server_context(server=McpServerInfo(name="server", version="1"), transport="stdio")
    completed = []
    observer = ElicitationObserver(lambda: ctx, lambda *args: completed.append(args))
    for request_id in range(1025):
        observer.sending(_message(JSONRPCRequest(
            jsonrpc="2.0", id=request_id, method="elicitation/create",
        )))

    assert len(observer._pending) == 1024
    for request_id in (0, 1, 1024, 1024):
        observer.received(_message(JSONRPCResponse(
            jsonrpc="2.0", id=request_id, result={"action": "accept"},
        )))
    assert len(completed) == 2
    assert all(captured is ctx and outcome.action == "accept" for captured, outcome in completed)
