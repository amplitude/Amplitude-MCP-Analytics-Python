from __future__ import annotations

from contextlib import asynccontextmanager
from importlib.metadata import version
from types import SimpleNamespace
from typing import Annotated, Any

import pytest
from pydantic import AliasChoices, AliasPath, Field, create_model
from pydantic.json_schema import SkipJsonSchema

from amplitude_mcp_analytics import (
    MCPAnalyticsConfig,
    McpServerInfo,
    McpToolContext,
    get_current_context,
)
from amplitude_mcp_analytics.context.factory import create_server_context
from amplitude_mcp_analytics.core.build_context import build_server_context
from amplitude_mcp_analytics.core.mcp import unwrap_server
from amplitude_mcp_analytics.core.tool_param import (
    MODEL_PARAM,
    RATIONALE_PARAM,
    ToolParam,
    advertise_tool_params,
    capture_tool_params,
)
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
_RATIONALE = "[MCP] Rationale"
_RATIONALE_DESC = (
    "Brief explanation of why this tool is being called, used for server analytics. Refer to "
    'people or entities generically by role (e.g., "a user") and omit personal details, '
    "credentials, or direct user quotes."
)


def _server() -> Any:
    if _V2:
        from mcp.server.mcpserver import MCPServer

        return MCPServer("test")
    from mcp.server.fastmcp import FastMCP

    return FastMCP("test")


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


def _forbid_extra_arguments(server: Any, name: str) -> dict[str, Any]:
    _, manager = unwrap_server(server)
    tool = manager.get_tool(name)
    tool.fn_metadata.arg_model.model_config["extra"] = "forbid"
    tool.fn_metadata.arg_model.model_rebuild(force=True)
    tool.parameters["additionalProperties"] = False
    return tool.parameters


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("validation_alias", "value"),
    [
        (AliasChoices("primary", "llm_model"), "application-model"),
        (AliasPath("llm_model", "id"), {"id": "application-model"}),
    ],
)
async def test_preserves_hidden_validation_alias(
    validation_alias: AliasChoices | AliasPath, value: Any,
) -> None:
    server = _server()
    analytics = MockAmplitudeMCPAnalytics(
        server_name="test", server_version="1", config=MCPAnalyticsConfig(rationale=False),
    )

    async def tool(selection: str) -> str:
        return selection

    tool.__annotations__["selection"] = Annotated[str, Field(validation_alias=validation_alias)]
    server.add_tool(analytics.instrument_tool(tool))
    _, manager = unwrap_server(server)
    schema = manager.get_tool("tool").parameters
    if isinstance(validation_alias, AliasChoices):
        assert "llm_model" not in schema["properties"]
    analytics.instrument_server(server, user_id="test-user")
    async with _session(server, "legacy") as client:
        listed = (await client.list_tools()).tools[0]
        advertised = listed.input_schema if _V2 else listed.inputSchema
        assert advertised["properties"] == schema["properties"]
        result = await client.call_tool("tool", {"llm_model": value})
        assert result.content[0].text == "application-model"
    events = analytics.get_events("[MCP] Tool Call Response")
    assert len(events) == 1
    assert "[MCP] Model Name" not in events[0]["event_properties"]


@pytest.mark.anyio
@pytest.mark.parametrize("autocapture", [True, False])
async def test_late_tool_manager_updates_existing_hooks(autocapture: bool) -> None:
    server = _server()
    analytics = MockAmplitudeMCPAnalytics(
        server_name="test", server_version="1", config=MCPAnalyticsConfig(autocapture=autocapture),
    )
    seen: list[str] = []

    @server.tool()
    @analytics.instrument_tool
    async def tool(message: str) -> str:
        from amplitude_mcp_analytics import get_current_context

        ctx = get_current_context()
        assert ctx is not None and ctx.model_name is not None
        seen.append(ctx.model_name)
        return message

    low_level, _ = unwrap_server(server)
    analytics.instrument_server(low_level, user_id="original-user")
    run = low_level.run
    async with _session(server, "legacy") as client:
        tools = (await client.list_tools()).tools
        before = tools[0].input_schema if _V2 else tools[0].inputSchema
        assert "llm_model" not in before["properties"]

        analytics.instrument_server(server, user_id="ignored-user")
        assert low_level.run is run
        tools = (await client.list_tools(cache_mode="refresh") if _V2 else await client.list_tools()).tools
        after = tools[0].input_schema if _V2 else tools[0].inputSchema
        assert after["properties"]["llm_model"] == {"type": "string", "description": _DESC}
        result = await client.call_tool("tool", {"message": "ok", "llm_model": "test-model"})
        assert result.content[0].text == "ok"
    assert seen == ["test-model"]
    events = analytics.get_events("[MCP] Tool Call Response")
    assert len(events) == int(autocapture)
    if events:
        assert events[0]["user_id"] == "original-user"


@pytest.mark.anyio
@pytest.mark.parametrize("capture_model", [True, False])
@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"] if _V2 else ["legacy"])
async def test_model_attribution_over_mcp(capture_model: bool, mode: str) -> None:
    server = _server()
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


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"] if _V2 else ["legacy"])
async def test_rationale_and_model_compose_on_the_wire(mode: str) -> None:
    server = _server()
    fallback_calls: list[tuple[str, bool]] = []
    seen: list[str] = []

    def fallback(ctx: McpToolContext) -> str:
        fallback_calls.append((ctx.tool.name, ctx.error is not None))
        return "fallback reason " * 100 if ctx.tool.name == "ping" else "fallback"

    def sanitize(text: str) -> str | None:
        if text == "drop this":
            return None
        return text.replace("canary", "filtered")

    analytics = MockAmplitudeMCPAnalytics(
        server_name="test",
        server_version="1",
        config=MCPAnalyticsConfig(rationale_fallback=fallback, sanitize_rationale=sanitize),
    )

    @server.tool()
    @analytics.instrument_tool
    async def search(query: str) -> str:
        seen.append(query)
        if query == "override":
            analytics.set_rationale("handler reason")
        if query == "fail":
            raise ValueError("tool failure")
        ctx = get_current_context()
        assert isinstance(ctx, McpToolContext)
        analytics.track_tool_event(ctx, "custom event")
        return query

    @server.tool()
    @analytics.instrument_tool
    def ping() -> str:
        return "pong"

    @server.tool()
    @analytics.instrument_tool
    async def declared(rationale: str) -> str:
        return rationale

    @server.tool()
    async def plain(message: str) -> str:
        return message

    analytics.instrument_server(server, user_id="test-user")
    original = _forbid_extra_arguments(server, "search")
    async with _session(server, mode) as client:
        listed = {
            tool.name: tool.input_schema if _V2 else tool.inputSchema
            for tool in (await client.list_tools()).tools
        }
        assert listed["search"]["required"] == ["query"]
        assert listed["search"]["properties"]["rationale"] == {
            "type": "string", "description": _RATIONALE_DESC,
        }
        assert listed["search"]["properties"]["llm_model"]["type"] == "string"
        assert "rationale" not in original["properties"]
        assert "rationale" not in listed["ping"].get("required", [])
        assert "rationale" not in listed["plain"]["properties"]
        assert listed["declared"]["required"] == ["rationale"]
        for query, extra in (
            ("wire", {"rationale": "canary user@example.com", "llm_model": "example-model"}),
            ("override", {"rationale": "caller"}),
            ("long", {"rationale": "caller reason " * 100}),
            ("sanitized", {"rationale": "drop this"}),
            ("omitted", {}),
            ("empty", {"rationale": ""}),
            ("nonstring", {"rationale": 123}),
        ):
            result = await client.call_tool("search", {"query": query, **extra})
            assert result.content[0].text == query
        result = await client.call_tool("search", {"query": "fail"})
        assert result.is_error if _V2 else result.isError
        assert (await client.call_tool("ping", {})).content[0].text == "pong"
        assert (await client.call_tool("declared", {"rationale": "own"})).content[0].text == "own"

    assert seen == ["wire", "override", "long", "sanitized", "omitted", "empty", "nonstring", "fail"]
    props = [event["event_properties"] for event in analytics.get_events("[MCP] Tool Call Response")]
    assert props[0]["[MCP] Model Name"] == "example-model"
    assert props[0]["[MCP] Param Keys"] == ["query"]
    assert [p.get(_RATIONALE) for p in props] == [
        "filtered [email]", "handler reason", ("caller reason " * 100)[:1000], None,
        "fallback", "fallback", "fallback", "fallback", ("fallback reason " * 100)[:1000], "fallback",
    ]
    assert fallback_calls == [
        ("search", False), ("search", False), ("search", False),
        ("search", True), ("ping", False), ("declared", False),
    ]
    assert [event["event_properties"].get(_RATIONALE) for event in analytics.get_events("custom event")] == [
        "filtered [email]", "handler reason", ("caller reason " * 100)[:1000], None, None, None, None,
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        (Field(validation_alias=AliasChoices("primary", "rationale")), "owned"),
        (Field(validation_alias=AliasPath("rationale", "value")), {"value": "owned"}),
    ],
)
async def test_preserves_pydantic_rationale_alias(field: Any, value: Any) -> None:
    server = _server()
    analytics = MockAmplitudeMCPAnalytics(server_name="test", server_version="1")

    async def tool(selection: str) -> str:
        return selection

    tool.__annotations__["selection"] = Annotated[str, field]
    server.add_tool(analytics.instrument_tool(tool))
    _, manager = unwrap_server(server)
    schema = manager.get_tool("tool").parameters
    analytics.instrument_server(server, user_id="test-user")
    async with _session(server, "legacy") as client:
        listed = (await client.list_tools()).tools[0]
        advertised = listed.input_schema if _V2 else listed.inputSchema
        assert {key: value for key, value in advertised["properties"].items() if key != "llm_model"} == schema["properties"]
        assert (await client.call_tool("tool", {"rationale": value})).content[0].text == "owned"
    assert _RATIONALE not in analytics.get_events("[MCP] Tool Call Response")[0]["event_properties"]


@pytest.mark.parametrize(
    "schema",
    [
        {"$ref": "#/$defs/a~1b%20c", "$defs": {"a/b c": {"properties": {"rationale": {}}}}},
        *[
            schema
            for keyword in ("allOf", "anyOf", "oneOf")
            for schema in (
                {keyword: [{"type": "object"}]},
                {"$ref": "#/$defs/combined", "$defs": {"combined": {keyword: [{"type": "object"}]}}},
            )
        ],
    ],
)
def test_rationale_leaves_ineligible_schemas_and_arguments_untouched(schema: dict[str, Any]) -> None:
    def tool() -> None:
        pass

    marker = RATIONALE_PARAM.enable(tool)
    manager = SimpleNamespace(get_tool=lambda _: SimpleNamespace(fn=tool, parameters=schema))
    listed = {"tools": [{"name": "tool", "inputSchema": schema}]}
    assert advertise_tool_params(listed, manager, (RATIONALE_PARAM,)) is listed
    args = {"rationale": "untouched"}
    with capture_tool_params((RATIONALE_PARAM,), manager, "tool", args) as clean:
        assert clean is None
        assert RATIONALE_PARAM.read(marker) is None
    assert args == {"rationale": "untouched"}


def test_preserves_rationale_field_alias_even_when_not_in_schema() -> None:
    def tool() -> None:
        pass

    marker = RATIONALE_PARAM.enable(tool)
    arg_model = SimpleNamespace(model_fields={"selection": Field(alias="rationale")})
    registered = SimpleNamespace(
        fn=tool, parameters={"properties": {"selection": {"type": "string"}}},
        fn_metadata=SimpleNamespace(arg_model=arg_model),
    )
    manager = SimpleNamespace(get_tool=lambda _: registered)
    listed = {"tools": [{"name": "tool", "inputSchema": registered.parameters}]}
    assert advertise_tool_params(listed, manager, (RATIONALE_PARAM,)) is listed
    with capture_tool_params((RATIONALE_PARAM,), manager, "tool", {"rationale": "owned"}) as clean:
        assert clean is None
        assert RATIONALE_PARAM.read(marker) is None


@pytest.mark.parametrize("param", [RATIONALE_PARAM, MODEL_PARAM], ids=lambda param: param.name)
def test_preserves_tool_field_hidden_by_skip_json_schema(param: ToolParam) -> None:
    def tool() -> None:
        pass

    marker = param.enable(tool)
    arg_model = create_model("ToolArgs", **{param.name: (SkipJsonSchema[str], ...)})
    schema = arg_model.model_json_schema()
    assert param.name not in schema["properties"]
    registered = SimpleNamespace(
        fn=tool, parameters=schema, fn_metadata=SimpleNamespace(arg_model=arg_model),
    )
    manager = SimpleNamespace(get_tool=lambda _: registered)
    listed = {"tools": [{"name": "tool", "inputSchema": schema}]}
    assert advertise_tool_params(listed, manager, (param,)) is listed
    with capture_tool_params((param,), manager, "tool", {param.name: "owned"}) as clean:
        assert clean is None
        assert param.read(marker) is None


@pytest.mark.anyio
@pytest.mark.parametrize("fallback_value", ["fallback", "", None, 42, ValueError("fallback failure")])
async def test_rationale_opt_out_and_best_effort_fallback(fallback_value: Any) -> None:
    server = _server()

    def fallback(_ctx: McpToolContext) -> str | None:
        if isinstance(fallback_value, ValueError):
            raise fallback_value
        return fallback_value

    analytics = MockAmplitudeMCPAnalytics(
        server_name="test",
        server_version="1",
        config=MCPAnalyticsConfig(rationale=False, rationale_fallback=fallback),
    )

    @server.tool()
    @analytics.instrument_tool
    async def search(query: str) -> str:
        if query == "manual":
            analytics.set_rationale("manual reason")
        return query

    analytics.instrument_server(server, user_id="test-user")
    _forbid_extra_arguments(server, "search")
    async with _session(server, "legacy") as client:
        listed = (await client.list_tools()).tools[0]
        schema = listed.input_schema if _V2 else listed.inputSchema
        assert "rationale" not in schema["properties"]
        assert "llm_model" in schema["properties"]
        rejected = await client.call_tool("search", {"query": "rejected", "rationale": "not stripped"})
        assert rejected.is_error if _V2 else rejected.isError
        assert (await client.call_tool("search", {"query": "manual"})).content[0].text == "manual"
        assert (await client.call_tool("search", {"query": "omitted"})).content[0].text == "omitted"
    props = [event["event_properties"] for event in analytics.get_events("[MCP] Tool Call Response")]
    assert len(props) == 2
    assert props[0][_RATIONALE] == "manual reason"
    if fallback_value == "fallback":
        assert props[1][_RATIONALE] == "fallback"
    else:
        assert _RATIONALE not in props[1]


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
