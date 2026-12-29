from __future__ import annotations

from contextlib import asynccontextmanager
from importlib.metadata import version
from types import SimpleNamespace
from typing import Any

import pytest

from amplitude_mcp_analytics import MCPAnalyticsConfig, McpServerInfo
from amplitude_mcp_analytics.context.factory import create_server_context
from amplitude_mcp_analytics.core.build_context import build_server_context
from amplitude_mcp_analytics.testing import MockAmplitudeMCPAnalytics
from amplitude_mcp_analytics.tracking.ctx_to_properties import (
    ctx_to_amplitude_fields,
    reserved_fields_to_properties,
)

_AI = "io.modelcontextprotocol/aiInvocation"
_CODEX = "x-codex-turn-metadata"
_DESC = (
    "The AI model ID making this tool call (e.g. 'claude-sonnet-4-20250514', 'gpt-4o'), "
    "or 'unknown' if unavailable."
)
_V2 = version("mcp").startswith("2.")


@asynccontextmanager
async def _session(server: Any, mode: str) -> Any:
    if _V2:
        from mcp import Client

        async with Client(server, mode=mode) as client:
            yield client
    else:
        from mcp.shared.memory import create_connected_server_and_client_session

        async with create_connected_server_and_client_session(server._mcp_server) as client:
            yield client


@pytest.mark.anyio
@pytest.mark.parametrize("capture_model", [True, False])
@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"] if _V2 else ["legacy"])
async def test_model_attribution_over_mcp(capture_model: bool, mode: str) -> None:
    if _V2:
        from mcp.server.mcpserver import MCPServer

        server = MCPServer("test")
    else:
        from mcp.server.fastmcp import FastMCP

        server = FastMCP("test")
    analytics = MockAmplitudeMCPAnalytics(
        server_name="test",
        server_version="1",
        config=MCPAnalyticsConfig(capture_model=capture_model),
    )

    @server.tool()
    @analytics.instrument_tool
    async def search(query: str) -> str:
        return query

    @server.tool()
    @analytics.instrument_tool
    async def owned(llm_model: str) -> str:
        return llm_model

    @server.tool()
    @analytics.instrument_tool
    async def fail(query: str) -> str:
        raise ValueError(query)

    analytics.instrument_server(server, user_id="test-user")
    async with _session(server, mode) as client:
        listed = {
            tool.name: tool.input_schema if _V2 else tool.inputSchema
            for tool in (await client.list_tools()).tools
        }
        assert listed["search"]["required"] == ["query"]
        assert listed["search"]["properties"].get("llm_model") == (
            {"type": "string", "description": _DESC} if capture_model else None
        )
        assert listed["owned"]["required"] == ["llm_model"]

        async def call(name: str, arguments: dict[str, Any], meta: dict[str, Any] | None = None) -> Any:
            if _V2 and meta is not None:
                from mcp.types import RequestParamsMeta

                meta = RequestParamsMeta(**meta)
            if _V2:
                return await client.call_tool(name, arguments, meta=meta)
            from mcp.types import (
                CallToolRequest,
                CallToolRequestParams,
                CallToolResult,
                ClientRequest,
            )

            return await client.send_request(
                ClientRequest(CallToolRequest(params=CallToolRequestParams(
                    name=name, arguments=arguments, _meta=meta,
                ))),
                CallToolResult,
            )

        def is_error(result: Any) -> bool:
            return result.is_error if _V2 else result.isError

        args = {"query": "ok"}
        with_report = {**args, "llm_model": " reported "}
        assert not is_error(await call("search", args))
        assert not is_error(await call(
            "search", with_report if capture_model else args,
            {_AI: {"model": " passive "}, _CODEX: {"model": "codex"}},
        ))
        assert not is_error(await call("search", args, {_AI: {"model": " "}, _CODEX: {"model": "codex"}}))
        assert (await call("owned", {"llm_model": "owned"})).content[0].text == "owned"
        if capture_model:
            assert not is_error(await call("search", with_report))
            assert not is_error(await call("search", {**args, "llm_model": " UnKnOwN "}))
            assert not is_error(await call("search", {**args, "llm_model": 42}))
            assert is_error(await call("fail", with_report))
            assert not is_error(await call("search", args))

    props = [event["event_properties"] for event in analytics.get_events("[MCP] Tool Call Response")]
    assert [(p.get("[MCP] Model Name"), p.get("[MCP] Model Source")) for p in props] == [
        (None, None), ("passive", "client-metadata"), ("codex", "client-metadata"), (None, None),
    ] + ([
        ("reported", "self-reported"), (None, None), (None, None),
        ("reported", "self-reported"), (None, None),
    ] if capture_model else [])
    assert props[3]["[MCP] Param Keys"] == ["llm_model"]
    for p in props[:3] + props[4:]:
        assert p["[MCP] Param Keys"] == ["query"]
        assert p["[MCP] Request Size"] == props[0]["[MCP] Request Size"]


@pytest.mark.parametrize(
    ("auth", "headers", "expected"),
    [
        ({"client_id": "client"}, {"authorization": "Basic sample"}, "oauth"),
        ({"scopes": []}, {}, "oauth"),
        ({"resource": "urn:test"}, {}, "oauth"),
        ({"token": "synthetic-token"}, {"authorization": "Basic sample"}, "bearer"),
        (None, {"Authorization": "bEaReR sample", "X-API-Key": ""}, "bearer"),
        (None, {"Authorization": "Basic sample"}, "basic"),
        (None, {"authorization": "Digest sample", "x-api-key": ""}, "api-key"),
        (None, {}, None),
    ],
)
def test_auth_type_precedence(auth: Any, headers: dict[str, str], expected: str | None) -> None:
    request = SimpleNamespace(auth_info=auth, request=SimpleNamespace(headers=headers))
    base = create_server_context(server=McpServerInfo(name="test"), transport="streamable-http")
    assert build_server_context(base, request_context=request).auth_type == expected
    base.auth_type = "custom"
    assert build_server_context(base, request_context=request).auth_type == "custom"


@pytest.mark.parametrize(
    ("resource", "expected"),
    [
        (" https:Example.com?secret=sample#fragment ", "https://example.com/"),
        ("custom://Example.com/a?secret=sample#fragment", "custom://Example.com/a"),
        ("urn:example:resource?secret=sample#fragment", "urn:example:resource"),
        (" not an absolute URL ", "not an absolute URL"),
        (" ", None),
    ],
)
def test_oauth_resource_forms(resource: str, expected: str | None) -> None:
    request = SimpleNamespace(auth_info={"resource": resource})
    base = create_server_context(server=McpServerInfo(name="test"), transport="streamable-http")
    assert build_server_context(base, request_context=request).oauth_resource == expected


@pytest.mark.parametrize("scopes", [[" read ", "write", "read", "", 1], " write  read\tread "])
def test_oauth_normalizes_claims_and_excludes_credentials(scopes: Any) -> None:
    class Headers(dict[str, str]):
        def __getitem__(self, key: str) -> str:
            assert key.lower() not in {"authorization", "x-api-key"}
            return super().__getitem__(key)

    auth = {
        "client_id": "client", "scopes": scopes, "token": "synthetic-token",
        "resource": " HTTPS://user:password@Example.com:443/a/%2e%2e/path?secret=sample#fragment ",
    }
    request = SimpleNamespace(
        auth_info=auth,
        request=SimpleNamespace(headers=Headers({
            "Authorization": "Bearer synthetic-bearer", "X-API-Key": "synthetic-key",
            "user-agent": "example",
        })),
    )
    base = create_server_context(server=McpServerInfo(name="test"), transport="streamable-http")
    seen: list[Any] = []
    ctx = build_server_context(
        base,
        request_context=request,
        resolve_identity=lambda claims: seen.append(claims),
        resolve_client_info=lambda inputs: seen.append(inputs),
    )
    assert seen[0] == {key: value for key, value in auth.items() if key != "token"}
    assert seen[1].auth_info == seen[0]
    assert seen[1].headers == {"user-agent": "example"}
    assert ctx.oauth_scopes == ["read", "write"]
    assert ctx.oauth_resource == "https://example.com/path"
    assert ctx.client is not None and ctx.client.oauth_client_id == "client"
    wire = reserved_fields_to_properties(ctx_to_amplitude_fields(ctx).event_properties)
    assert {key: value for key, value in wire.items() if "OAuth" in key or "Auth Type" in key} == {
        "[MCP] OAuth Client ID": "client",
        "[MCP] OAuth Scopes": ["read", "write"],
        "[MCP] OAuth Resource": "https://example.com/path",
        "[MCP] Auth Type": "oauth",
    }
    next_ctx = build_server_context(base, request_context=SimpleNamespace())
    assert next_ctx.auth_type is next_ctx.oauth_scopes is next_ctx.oauth_resource is None
    assert next_ctx.client is not None and next_ctx.client.oauth_client_id is None
