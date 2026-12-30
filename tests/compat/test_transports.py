"""Real stdio and loopback Streamable HTTP coverage across both MCP eras."""

from __future__ import annotations

import json
import socket
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
import uvicorn
from mcp.types import Implementation

from amplitude_mcp_analytics import MCPAnalyticsConfig, SetIdentityInput, set_rationale
from amplitude_mcp_analytics.core.mcp import current_request_context
from amplitude_mcp_analytics.core.server_scope import current_server_scope
from amplitude_mcp_analytics.testing import MockAmplitudeMCPAnalytics

V2 = version("mcp").split(".")[0] == "2"
pytestmark = pytest.mark.anyio
RESPONSE = "[MCP] Tool Call Response"
INITIALIZED = "[MCP] Session Initialized"
ENDED = "[MCP] Session Ended"


def _assert_raw_attribution(
    props: dict[str, Any],
    name: str,
    *,
    client_version: str | None = None,
    user_agent: str | None = None,
    protocol_version: str | None = None,
) -> None:
    for key, expected in {
        "[MCP] Client Name": name,
        "[MCP] Client Version": client_version,
        "[MCP] User Agent": user_agent,
        "[MCP] Protocol Version": protocol_version,
    }.items():
        if expected is None:
            assert key not in props
        else:
            assert props[key] == expected


@asynccontextmanager
async def client_connection(target: Any, name: str, mode: str = "legacy", client_version: str = "7"):
    info = Implementation(name=name, version=client_version)
    async with AsyncExitStack() as stack:
        if V2:
            from mcp import Client

            client = await stack.enter_async_context(
                Client(target, mode=mode, client_info=info, read_timeout_seconds=10)
            )
        else:
            from mcp import ClientSession
            from mcp.client.stdio import stdio_client
            from mcp.client.streamable_http import streamablehttp_client

            if isinstance(target, str):
                read, write, _ = await stack.enter_async_context(streamablehttp_client(target))
            else:
                read, write = await stack.enter_async_context(stdio_client(target))
            client = await stack.enter_async_context(ClientSession(read, write, client_info=info))
            await client.initialize()
        yield client


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
async def test_stdio_transport_and_lifecycle(tmp_path: Path, mode: str) -> None:
    from mcp.client.stdio import StdioServerParameters

    if mode != "legacy" and not V2:
        pytest.skip("The modern protocol requires mcp 2.x")

    output = tmp_path / "events.json"
    script = Path(__file__).with_name("stdio_server.py")
    params = StdioServerParameters(command=sys.executable, args=[str(script), str(output)])
    with anyio.fail_after(25):
        async with client_connection(params, "stdio-client", mode) as client:
            listed = await client.list_tools()
            assert [tool.name for tool in listed.tools] == ["echo"]
            result = await client.call_tool("echo", {"label": "hello"})
            assert result.content[0].text == "hello"
    events = json.loads(output.read_text(encoding="utf-8"))
    if mode != "legacy":
        assert not any(e["event_type"] in {INITIALIZED, ENDED} for e in events)
        assert {e["event_type"] for e in events} == {RESPONSE, "[MCP] Tools Listed"}
        for event in events:
            props = event["event_properties"]
            assert props["[MCP] Transport"] == "stdio"
            assert props["[MCP] Client Name Source"] == "request-metadata"
            _assert_raw_attribution(props, "stdio-client", client_version="7", protocol_version=mode)
        return
    assert sum(e["event_type"] == INITIALIZED for e in events) == 1
    assert sum(e["event_type"] == ENDED for e in events) == 1
    assert sum(e["event_type"] == RESPONSE for e in events) == 1
    assert any(e["event_type"] == "[MCP] Tools Listed" for e in events)
    negotiated = next(
        e["event_properties"]["[MCP] Protocol Version"]
        for e in events if e["event_type"] == INITIALIZED
    )
    assert negotiated.startswith("20")
    for event in events:
        props = event["event_properties"]
        assert props["[MCP] Transport"] == "stdio"
        assert props["[MCP] Anchor Type"] == "process"
        assert event["user_id"].startswith("process:")
        assert props["[MCP] Protocol Version"] == negotiated
        assert props["[MCP] Client Name Source"] == "handshake"
        assert "[MCP] User Agent" not in props
        _assert_raw_attribution(
            props, "stdio-client", client_version="7", protocol_version=negotiated,
        )


@asynccontextmanager
async def http_server(app: Any):
    # Pre-bind port zero to avoid a free-port lookup race.
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="on"))
        stopped = anyio.Event()

        async def serve() -> None:
            try:
                await server.serve(sockets=[listener])
            finally:
                stopped.set()

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(serve)
            try:
                with anyio.fail_after(10):
                    while not server.started:
                        await anyio.sleep(0.01)
                yield f"http://127.0.0.1:{port}/mcp"
            finally:
                server.should_exit = True
                with anyio.fail_after(10):
                    await stopped.wait()
    # The task group has awaited shutdown and the listening socket is closed.
    with socket.socket() as probe:
        assert probe.connect_ex(("127.0.0.1", port)) != 0


@pytest.mark.skipif(not V2, reason="Requires MCP 2.x")
async def test_legacy_http_server_scope_elicitation_resolves_identity() -> None:
    from mcp import Client
    from mcp.server.mcpserver import MCPServer
    from mcp.types import ElicitResult

    server = MCPServer("http-compat")
    analytics = MockAmplitudeMCPAnalytics(
        server_name="http-compat",
        server_version="1",
        config=MCPAnalyticsConfig(autocapture={"server_events": True, "session_lifecycle": False}),
    )
    def resolve_identity(_auth_info):
        ctx = current_request_context()
        user_id = "request-user" if ctx is not None and ctx.method == "tools/call" else "other-user"
        return SetIdentityInput(user_id=user_id)

    analytics.instrument_server(server, user_id="static-user", resolve_identity=resolve_identity)

    @server.tool()
    async def confirm() -> str:
        ctx = current_request_context()
        assert ctx is not None
        result = await ctx.session.elicit_form(
            "Confirm", {"type": "object", "properties": {}}, related_request_id=ctx.request_id,
        )
        return result.action

    async def decline(_context, _params):
        return ElicitResult(action="decline")

    async with http_server(server.streamable_http_app()) as url:
        async with Client(url, mode="legacy", elicitation_callback=decline, read_timeout_seconds=10) as client:
            result = await client.call_tool("confirm")
            assert result.content[0].text == "decline"

    events = analytics.get_events("[MCP] Elicitation Completed")
    assert len(events) == 1
    assert events[0]["user_id"] == "request-user"
    props = events[0]["event_properties"]
    assert "[MCP] Tool Name" not in props
    assert props["[MCP] Transport"] == "streamable-http"
    assert props["[MCP] Protocol Version"] == "2025-11-25"
    assert not analytics.get_events(INITIALIZED)
    assert not analytics.get_events(ENDED)


@pytest.mark.skipif(not V2, reason="Requires MCP 2.x")
async def test_legacy_http_inherits_handshake_capabilities() -> None:
    from mcp import Client
    from mcp.server.mcpserver import MCPServer
    from mcp.types import ElicitResult, RequestParamsMeta

    server = MCPServer("http-compat")
    analytics = MockAmplitudeMCPAnalytics(server_name="http-compat", server_version="1")
    analytics.instrument_server(server, user_id="http-user")

    async def decline(_context, _params):
        return ElicitResult(action="decline")

    async with http_server(server.streamable_http_app(json_response=True)) as url:
        async with Client(url, mode="legacy", elicitation_callback=decline, read_timeout_seconds=10) as client:
            for meta in (
                None,
                RequestParamsMeta(clientCapabilities={"sampling": {"tools": {}}}),
                RequestParamsMeta(clientCapabilities={}),
            ):
                await client.list_tools(meta=meta, cache_mode="bypass")

    initialized = analytics.get_events(INITIALIZED)
    key = "[MCP] Client Capabilities"
    capabilities = ["elicitation", "elicitation.form", "elicitation.url"]
    assert initialized[0]["event_properties"][key] == capabilities
    listed = analytics.get_events("[MCP] Tools Listed")
    assert [event["event_properties"].get(key) for event in listed] == [
        capabilities, ["sampling", "sampling.tools"], None,
    ]


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
async def test_streamable_http_transport_and_client_isolation(mode: str) -> None:
    if mode != "legacy" and not V2:
        pytest.skip("The modern protocol requires mcp 2.x")
    if V2:
        from mcp.server.mcpserver import MCPServer

        server = MCPServer("http-compat")
        app = server.streamable_http_app(json_response=True)
    else:
        from mcp.server.fastmcp import FastMCP

        server = FastMCP("http-compat", json_response=True)
        app = server.streamable_http_app()
    analytics = MockAmplitudeMCPAnalytics(server_name="http-compat", server_version="1")
    analytics.instrument_server(server, user_id="http-user")
    scopes = []
    sessions = []
    versions = {"client-one": "7", "client-two": "8"}

    @server.tool()
    @analytics.instrument_tool(name="echo")
    async def echo(label: str) -> str:
        scope = current_server_scope()
        ctx = current_request_context()
        assert ctx.request is not None
        if V2:
            assert scope is not None and not scope.transport_persists
            assert scope.ctx.client is None  # No handshake cached on this fresh request scope.
            scopes.append(scope)
            sessions.append(
                (ctx.session.client_params.client_info.name, ctx.session.protocol_version)
            )
        await anyio.sleep(0)
        set_rationale(label)
        return label

    if V2:

        async def unexpected_run(*args: Any, **kwargs: Any) -> None:
            pytest.fail("v2 HTTP must bypass Server.run")

        server._lowlevel_server.run = unexpected_run

    async def exercise(url: str, name: str) -> None:
        async with client_connection(url, name, mode, client_version=versions[name]) as client:
            listed = await client.list_tools()
            assert [tool.name for tool in listed.tools] == ["echo"]
            for _ in range(2):
                result = await client.call_tool("echo", {"label": name})
                assert result.content[0].text == name

    with anyio.fail_after(30):
        async with http_server(app) as url:
            async with anyio.create_task_group() as clients:
                clients.start_soon(exercise, url, "client-one")
                clients.start_soon(exercise, url, "client-two")
    responses = analytics.get_events(RESPONSE)
    assert len(responses) == 4
    for event in analytics.events:
        props = event["event_properties"]
        assert props["[MCP] Transport"] == "streamable-http"
        assert props["[MCP] Anchor Type"] != "process"
    assert {e["event_properties"]["[MCP] Client Name"] for e in responses} == {
        "client-one",
        "client-two",
    }
    protocol_by_client = {
        event["event_properties"]["[MCP] Client Name"]:
        event["event_properties"]["[MCP] Protocol Version"]
        for event in analytics.get_events(INITIALIZED)
    }
    user_agent = f"python-httpx2/{version('httpx2')}" if V2 else f"python-httpx/{httpx.__version__}"
    for event in responses:
        props = event["event_properties"]
        assert props["[MCP] Client Name"] == props["[MCP] Rationale"]
        assert props["[MCP] Client Name Source"] == (
            "handshake" if mode == "legacy" else "request-metadata"
        )
        if mode != "legacy":
            assert props["[MCP] Protocol Version"] == "2026-07-28"
        elif V2:
            assert props["[MCP] Protocol Version"] == sessions[0][1]
        else:
            assert props["[MCP] Protocol Version"].startswith("2025-")
        _assert_raw_attribution(
            props,
            props["[MCP] Rationale"],
            client_version=versions[props["[MCP] Rationale"]],
            user_agent=user_agent,
            protocol_version=protocol_by_client[props["[MCP] Rationale"]] if mode == "legacy" else mode,
        )
    if V2:
        assert len({id(scope) for scope in scopes}) == 4
        assert {name for name, _ in sessions} == {"client-one", "client-two"}
        assert not analytics.get_events(ENDED)
    if mode == "legacy":
        assert len(analytics.get_events(INITIALIZED)) == 2
    else:
        assert not analytics.get_events(INITIALIZED)


@pytest.mark.parametrize("use_resolver", [False, True], ids=["anchor", "resolved-identity"])
async def test_stateful_http_emits_session_id_digests(use_resolver: bool) -> None:
    if V2:
        from mcp.server.mcpserver import MCPServer

        server = MCPServer("http-compat")
        app = server.streamable_http_app(stateless_http=False, json_response=True)
    else:
        from mcp.server.fastmcp import FastMCP

        server = FastMCP("http-compat", stateless_http=False, json_response=True)
        app = server.streamable_http_app()
    analytics = MockAmplitudeMCPAnalytics(server_name="http-compat", server_version="1")

    def resolver(_: dict[str, Any] | None) -> SetIdentityInput:
        return SetIdentityInput(user_id="resolved-user")

    resolve_identity = resolver if use_resolver else None
    analytics.instrument_server(server, resolve_identity=resolve_identity)
    session_ids: list[str] = []

    @server.tool()
    @analytics.instrument_tool(name="echo", resolve_identity=resolve_identity)
    async def echo(label: str) -> str:
        ctx = current_request_context()
        assert ctx.request is not None
        session_ids.append(ctx.request.headers["mcp-session-id"])
        return label

    with anyio.fail_after(25):
        async with http_server(app) as url:
            for name in ("client-one", "client-two"):
                async with client_connection(url, name) as client:
                    for _ in range(2):
                        result = await client.call_tool("echo", {"label": name})
                        assert result.content[0].text == name

    first, first_again, second, second_again = session_ids
    assert first and second and first != second
    assert first == first_again and second == second_again
    serialized_events = json.dumps(analytics.events)
    assert all(session_id not in serialized_events for session_id in (first, second))

    calls = analytics.get_events(RESPONSE)
    assert len(calls) == len(session_ids)
    digests = [sha256(session_id.encode("utf-8")).hexdigest() for session_id in session_ids]
    emitted_digests = []
    for event, digest in zip(calls, digests, strict=True):
        assert event["event_properties"]["[MCP] Anchor Type"] == "session-id"
        emitted_digest = event["event_properties"]["[MCP] Session ID"]
        assert emitted_digest == digest
        emitted_digests.append(emitted_digest)
        assert event["user_id"] == ("resolved-user" if use_resolver else f"session-id:{digest}")
    assert len(set(emitted_digests)) == 2


@pytest.mark.skipif(V2, reason="Exercises the mcp 1.x legacy HTTP adapter")
@pytest.mark.parametrize("stateless", [False, True], ids=["stateful", "fresh-per-request"])
async def test_legacy_http_uses_negotiated_version_when_request_omits_it(stateless: bool) -> None:
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("http-compat", json_response=True, stateless_http=stateless)
    analytics = MockAmplitudeMCPAnalytics(server_name="http-compat", server_version="1")
    analytics.instrument_server(server, user_id="http-user")

    @server.tool()
    @analytics.instrument_tool(name="echo")
    async def echo(label: str) -> str:
        return label

    async with http_server(server.streamable_http_app()) as url, httpx.AsyncClient(
        headers={
            "accept": "application/json, text/event-stream",
            "user-agent": "claude-code/2.1.311 (sdk-cli)",
        }
    ) as client:
        async def post(**message: Any) -> httpx.Response:
            return await client.post(url, json={"jsonrpc": "2.0", **message})

        if stateless:
            rejected = await post(
                id=0, method="initialize", params={
                    "protocolVersion": "2025-11-25", "capabilities": {},
                    "clientInfo": {"name": "rejected-client"},
                },
            )
            assert "error" in rejected.json()
            assert not analytics.get_events(INITIALIZED)

        initialized = await post(
            id=1, method="initialize", params={
                "protocolVersion": "1900-01-01", "capabilities": {},
                "clientInfo": {"name": "cursor-vscode", "version": "1.0.0"},
            },
        )
        initialized.raise_for_status()
        negotiated = initialized.json()["result"]["protocolVersion"]
        assert negotiated != "1900-01-01"
        session_id = initialized.headers.get("mcp-session-id")
        if session_id:
            client.headers["mcp-session-id"] = session_id
        assert (await post(method="notifications/initialized")).status_code == 202
        call = await post(
            id=2, method="tools/call", params={"name": "echo", "arguments": {"label": "hello"}},
        )
        assert call.json()["result"]["content"][0]["text"] == "hello"

        if not stateless:
            await post(
                id=3, method="tools/call", params={
                    "name": "echo", "arguments": {"label": "override"},
                    "_meta": {
                        "io.modelcontextprotocol/clientInfo": {"name": "openai-mcp"},
                        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    },
                },
            )
            await post(
                id=4, method="tools/call",
                params={"name": "echo", "arguments": {"label": "after-override"}},
            )

    init = analytics.get_events(INITIALIZED)[0]["event_properties"]
    _assert_raw_attribution(
        init, "cursor-vscode", client_version="1.0.0",
        user_agent="claude-code/2.1.311 (sdk-cli)", protocol_version=negotiated,
    )
    assert init["[MCP] Protocol Version"] == negotiated
    assert init["[MCP] Client Family"] == "cursor"
    assert init["[MCP] Client Surface"] == "vscode"
    assert init["[MCP] Client Name Source"] == "handshake"
    assert init["[MCP] Client Family Source"] == "client-name"
    props = analytics.get_events(RESPONSE)[0]["event_properties"]
    if stateless:
        _assert_raw_attribution(props, "unknown", user_agent="claude-code/2.1.311 (sdk-cli)")
        assert "[MCP] Protocol Version" not in props
        assert props["[MCP] Client Name"] == "unknown"
        assert props["[MCP] Client Name Source"] == "none"
        assert props["[MCP] Client Family"] == "claude-code"
        assert props["[MCP] Client Surface"] == "cli"
        assert props["[MCP] Client Family Source"] == "user-agent"
        assert not analytics.get_events(ENDED)
    else:
        _assert_raw_attribution(
            props, "cursor-vscode", client_version="1.0.0",
            user_agent="claude-code/2.1.311 (sdk-cli)", protocol_version=negotiated,
        )
        assert props["[MCP] Protocol Version"] == negotiated
        assert props["[MCP] Client Name Source"] == "handshake"
        assert props["[MCP] Client Family"] == "cursor"
        ended = analytics.get_events(ENDED)[0]["event_properties"]
        assert ended["[MCP] Protocol Version"] == negotiated
        assert "[MCP] User Agent" not in ended

        _, overridden, later = [
            event["event_properties"] for event in analytics.get_events(RESPONSE)
        ]
        assert overridden["[MCP] Client Name Source"] == "request-metadata"
        assert overridden["[MCP] Client Family"] == "chatgpt"
        assert "[MCP] Client Version" not in overridden
        assert overridden["[MCP] Protocol Version"] == "2026-07-28"
        assert later["[MCP] Client Name Source"] == "handshake"
        assert later["[MCP] Client Family"] == "cursor"
        assert later["[MCP] Protocol Version"] == negotiated


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
async def test_sessionless_tool_call_without_initialize_or_client_info(mode: str) -> None:
    if mode != "legacy" and not V2:
        pytest.skip("The modern protocol requires mcp 2.x")
    if V2:
        from mcp.server.mcpserver import MCPServer

        server = MCPServer("http-compat")
        app = server.streamable_http_app(stateless_http=True, json_response=True)
    else:
        from mcp.server.fastmcp import FastMCP

        server = FastMCP("http-compat", stateless_http=True, json_response=True)
        app = server.streamable_http_app()
    analytics = MockAmplitudeMCPAnalytics(server_name="http-compat", server_version="1")
    analytics.instrument_server(server, user_id="http-user")

    @server.tool()
    @analytics.instrument_tool(name="echo")
    async def echo(label: str) -> str:
        return label

    headers = {
        "accept": "application/json, text/event-stream",
        "user-agent": "python-httpx/0.28.1",
    }
    params: dict[str, Any] = {"name": "echo", "arguments": {"label": "hello"}}
    if mode != "legacy":
        headers.update({"mcp-protocol-version": mode, "mcp-method": "tools/call", "mcp-name": "echo"})
        params["_meta"] = {
            "io.modelcontextprotocol/protocolVersion": mode,
            "io.modelcontextprotocol/clientCapabilities": {},
        }

    with anyio.fail_after(15):
        async with http_server(app) as url, httpx.AsyncClient(headers=headers) as client:
            response = await client.post(url, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params,
            })
            assert response.is_success, response.text
            assert "mcp-session-id" not in response.headers
            assert response.json()["result"]["content"][0]["text"] == "hello"

    assert not analytics.get_events(INITIALIZED)
    assert not analytics.get_events(ENDED)
    calls = analytics.get_events(RESPONSE)
    assert len(calls) == 1
    # The v2 legacy stateless adapter seeds its public context with the wire default.
    protocol_version = ("2025-03-26" if V2 else None) if mode == "legacy" else mode
    _assert_raw_attribution(
        calls[0]["event_properties"], "unknown", user_agent=headers["user-agent"],
        protocol_version=protocol_version,
    )
