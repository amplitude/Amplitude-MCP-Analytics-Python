"""Ports test/tracking/instrument-tool.test.ts (Node) — the tool wrapper.

Adapted to the Python seam: Node resolved per-request facts from the handler's
``extra`` argument; Python resolves them from the SDK's ambient request frame,
so direct invocation here binds the scope via ``mock._server_ctx = <ctx>``
(mirroring Node's cast to ``_serverCtx``) and the request-frame-derived paths
(session id / traceparent / headers from ``extra``) live in
``test_build_context.py`` instead. A Python-only concern is added on top: the
wrapper must preserve the handler's sync/async nature, because FastMCP builds
its dispatch around ``inspect.iscoroutinefunction``."""

from __future__ import annotations

import inspect
import json
import logging
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

try:
    from mcp.server.fastmcp import FastMCP
    from mcp.shared.memory import create_connected_server_and_client_session
except ModuleNotFoundError:
    FastMCP = None
from mcp.server.lowlevel import Server
from mcp.types import CallToolResult, Implementation, TextContent, Tool
from pydantic import Field

from amplitude_mcp_analytics import (
    AmplitudeMCPAnalytics,
    MCPAnalyticsConfig,
    McpToolMeta,
    SetIdentityInput,
    get_current_context,
    set_identity,
)
from amplitude_mcp_analytics.core.mcp import _request_context
from amplitude_mcp_analytics.testing import MockAmplitudeMCPAnalytics
from conftest import server_ctx, tenant

RESPONSE = "[MCP] Tool Call Response"
TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
META_TRACE_ID = "0af7651916cd43dd8448eb211c80319c"

OK = {"content": [{"type": "text", "text": "ok"}]}


def make_mock(config: MCPAnalyticsConfig | None = None) -> MockAmplitudeMCPAnalytics:
    return MockAmplitudeMCPAnalytics(
        server_name="my-server", server_version="1.0.0", config=config
    )


def bind(mock: MockAmplitudeMCPAnalytics) -> None:
    """Bind the last-connected fallback scope the way Node's tests cast onto
    `_serverCtx`. Identity floors to anonymous inside `build_tool_context`; the
    tenant keeps the events above the anonymous-floor skip rule (an event with
    neither identity nor tenant is silently dropped — a vacuous pass)."""
    mock._server_ctx = server_ctx(
        transport="streamable-http", identity=None, tenant=tenant()
    )


@pytest.mark.parametrize("authenticated", [False, True])
@pytest.mark.parametrize(
    ("header", "meta", "expected_trace_id"),
    [
        (f"00-{TRACE_ID.upper()}-00f067aa0ba902b7-01", META_TRACE_ID, TRACE_ID),
        (None, META_TRACE_ID, META_TRACE_ID),
        ("malformed", META_TRACE_ID, META_TRACE_ID),
        ("malformed", None, None),
        (None, None, None),
    ],
)
def test_emits_trace_id_on_stateless_tool_events(
    authenticated: bool, header: str | None, meta: str | None, expected_trace_id: str | None
) -> None:
    mock = make_mock()
    mock._server_ctx = server_ctx(transport="streamable-http", identity=None)
    scope = (
        {"user": SimpleNamespace(access_token=SimpleNamespace(client_id="oauth-client"))}
        if authenticated
        else {}
    )
    request = SimpleNamespace(headers={"traceparent": header} if header else {}, scope=scope)
    request_meta = {"traceparent": f"00-{meta}-b7ad6b7169203331-01"} if meta else {}

    def resolve_identity(auth_info: dict[str, Any] | None) -> SetIdentityInput:
        if auth_info and auth_info.get("client_id") == "oauth-client":
            return SetIdentityInput(user_id="authenticated-user")
        return SetIdentityInput()

    def handler() -> dict[str, Any]:
        return OK

    wrapped = mock.instrument_tool(handler, name="search_docs", resolve_identity=resolve_identity)
    token = _request_context.set(SimpleNamespace(request=request, meta=request_meta))
    try:
        assert wrapped() == OK
    finally:
        _request_context.reset(token)

    events = mock.get_events(RESPONSE)
    if not authenticated and expected_trace_id is None:
        assert not events
        return

    assert len(events) == 1
    event = events[0]
    assert event["user_id"] == (
        "authenticated-user" if authenticated else f"trace:{expected_trace_id}"
    )
    props = event["event_properties"]
    assert props["[MCP] Session ID"] == "no-session"
    if expected_trace_id is None:
        assert "[MCP] Trace ID" not in props
    else:
        assert props["[MCP] Trace ID"] == expected_trace_id


@pytest.mark.anyio
async def test_wraps_the_native_handler_unchanged_and_exposes_ctx() -> None:
    mock = make_mock()
    received: Any = None
    seen_ctx: Any = None

    async def handler(q: str) -> dict[str, Any]:
        nonlocal received, seen_ctx
        received = q  # native args pass through untouched
        seen_ctx = get_current_context()
        return OK

    wrapped = mock.instrument_tool(
        handler, McpToolMeta(name="search_docs", owner="docs-team")
    )
    bind(mock)

    result = await wrapped(q="hi")

    assert result == OK
    assert received == "hi"
    assert seen_ctx is not None
    assert seen_ctx.tool.name == "search_docs"
    assert seen_ctx.tool.owner == "docs-team"
    assert seen_ctx.tenant == tenant()
    assert seen_ctx.transport == "streamable-http"  # inherited from server scope


@pytest.mark.anyio
async def test_emits_the_response_event_with_outcome_and_duration_on_success() -> None:
    mock = make_mock()

    async def handler(q: str) -> dict[str, Any]:
        return OK

    wrapped = mock.instrument_tool(handler, name="search_docs")
    bind(mock)

    await wrapped(q="hi")

    events = mock.get_events(RESPONSE)
    assert len(events) == 1
    props = events[0]["event_properties"]
    assert props["[MCP] Is Error"] is False
    assert props["[MCP] Tool Name"] == "search_docs"
    duration = props["[MCP] Response Duration"]
    assert isinstance(duration, int) and duration >= 0
    # No error keys on a successful call.
    assert "[MCP] Error Message" not in props
    assert "[MCP] Error Type" not in props


def test_sync_handler_stays_sync_and_async_stays_coroutine_function() -> None:
    # FastMCP dispatches through iscoroutinefunction, so the wrapper flipping
    # a handler's nature would silently change execution semantics.
    mock = make_mock()

    def sync_handler(q: str) -> dict[str, Any]:
        return OK

    async def async_handler(q: str) -> dict[str, Any]:
        return OK

    wrapped_sync = mock.instrument_tool(sync_handler, name="sync_tool")
    wrapped_async = mock.instrument_tool(async_handler, name="async_tool")

    assert not inspect.iscoroutinefunction(wrapped_sync)
    assert inspect.iscoroutinefunction(wrapped_async)

    bind(mock)
    # A sync wrapper returns the result directly, never a coroutine/promise.
    result = wrapped_sync(q="hi")
    assert result == OK
    assert len(mock.get_events(RESPONSE)) == 1


@pytest.mark.anyio
async def test_emits_request_and_response_sizes_when_computable() -> None:
    mock = make_mock()

    async def with_args(q: str) -> dict[str, Any]:
        return OK

    async def no_args() -> dict[str, Any]:
        return OK

    wrapped_with = mock.instrument_tool(with_args, name="with_args")
    wrapped_without = mock.instrument_tool(no_args, name="no_args")
    bind(mock)

    await wrapped_with(q="hello")
    await wrapped_without()

    with_args_event, no_args_event = mock.get_events(RESPONSE)
    props = with_args_event["event_properties"]
    assert isinstance(props["[MCP] Request Size"], int) and props["[MCP] Request Size"] > 0
    assert isinstance(props["[MCP] Response Size"], int) and props["[MCP] Response Size"] > 0
    # No arguments → there is no request body to measure; nothing is fabricated.
    assert "[MCP] Request Size" not in no_args_event["event_properties"]
    assert isinstance(no_args_event["event_properties"]["[MCP] Response Size"], int)


@pytest.mark.anyio
async def test_measures_sizes_for_pydantic_results_and_arguments() -> None:
    # Neither side is guaranteed to be plain data: a low-level handler may
    # return a pydantic `CallToolResult` (the shape `is_error_result` already
    # understands) and a validated pydantic model may arrive as an argument.
    # `json.dumps` refuses both, so measuring with it silently drops the size
    # properties the documented contract promises via `model_dump_json`.
    mock = make_mock()
    result = CallToolResult(content=[TextContent(type="text", text="hello world")])
    request_model = TextContent(type="text", text="a query from the model")

    async def handler(payload: TextContent) -> CallToolResult:
        return result

    wrapped = mock.instrument_tool(handler, name="pydantic_tool")
    bind(mock)

    await wrapped(payload=request_model)

    props = mock.get_events(RESPONSE)[0]["event_properties"]
    assert props["[MCP] Response Size"] == len(
        result.model_dump_json(by_alias=True, exclude_none=True).encode("utf-8")
    )
    assert isinstance(props["[MCP] Request Size"], int)
    assert props["[MCP] Request Size"] > 0

    await wrapped(request_model)

    assert _props(mock)["[MCP] Request Size"] == len(
        request_model.model_dump_json(by_alias=True, exclude_none=True).encode("utf-8")
    )


@pytest.mark.anyio
async def test_an_unserializable_argument_still_omits_the_size() -> None:
    # Teaching the serializer about pydantic must not turn "not measurable"
    # into a fabricated number: a FastMCP `Context`-shaped argument has no
    # JSON form, so the property stays absent and the event still emits.
    mock = make_mock()

    class NotSerializable:
        pass

    async def handler(payload: Any) -> dict[str, Any]:
        return OK

    wrapped = mock.instrument_tool(handler, name="opaque_tool")
    bind(mock)

    await wrapped(payload=NotSerializable())

    props = mock.get_events(RESPONSE)[0]["event_properties"]
    assert "[MCP] Request Size" not in props
    assert props["[MCP] Is Error"] is False


@pytest.mark.anyio
async def test_plain_dict_sizes_are_unchanged() -> None:
    # Guard the common path against the pydantic-aware measurement: a plain
    # dict result must still measure as its compact JSON, byte for byte.
    mock = make_mock()

    async def handler(q: str) -> dict[str, Any]:
        return OK

    wrapped = mock.instrument_tool(handler, name="plain_tool")
    bind(mock)

    await wrapped(q="hello")

    props = mock.get_events(RESPONSE)[0]["event_properties"]
    assert props["[MCP] Response Size"] == len(
        json.dumps(OK, separators=(",", ":")).encode("utf-8")
    )
    assert props["[MCP] Request Size"] == len(
        json.dumps({"q": "hello"}, separators=(",", ":")).encode("utf-8")
    )


@pytest.mark.anyio
async def test_async_is_error_result_is_a_failure() -> None:
    # The MCP in-band error channel: the handler RETURNS (does not throw) but
    # signals failure with isError: true.
    mock = make_mock()
    seen_ctx: Any = None

    async def handler() -> dict[str, Any]:
        nonlocal seen_ctx
        seen_ctx = get_current_context()
        return {"content": [{"type": "text", "text": "chart not found"}], "isError": True}

    wrapped = mock.instrument_tool(handler, name="get_chart")
    bind(mock)

    result = await wrapped()

    # The result still flows back to the SDK untouched.
    assert result["isError"] is True
    events = mock.get_events(RESPONSE)
    assert len(events) == 1
    props = events[0]["event_properties"]
    assert props["[MCP] Is Error"] is True
    assert props["[MCP] Tool Name"] == "get_chart"
    assert props["[MCP] Error Message"] == "chart not found"
    assert props["[MCP] Error Type"] == "returned_error"
    assert seen_ctx.error is not None and seen_ctx.error.type == "returned_error"


def test_sync_is_error_result_is_a_failure_and_sanitizer_applies() -> None:
    # The SYNC arm guards the sanitizer-bypass regression: both wrapper shapes
    # must funnel through the same record path, so the sanitizer applies to a
    # synchronously returned in-band error exactly as it does to an async one.
    mock = make_mock(MCPAnalyticsConfig(sanitize_error_message=lambda _m: "<redacted>"))

    def handler() -> dict[str, Any]:
        return {"content": [{"type": "text", "text": "bad input"}], "isError": True}

    wrapped = mock.instrument_tool(handler, name="sync_returns_error")
    bind(mock)

    result = wrapped()
    assert result["isError"] is True

    events = mock.get_events(RESPONSE)
    assert len(events) == 1
    props = events[0]["event_properties"]
    assert props["[MCP] Is Error"] is True
    assert props["[MCP] Error Message"] == "<redacted>"  # raw 'bad input' never emitted
    assert props["[MCP] Error Type"] == "returned_error"


@pytest.mark.anyio
async def test_async_throw_is_classified_emitted_and_reraised() -> None:
    mock = make_mock()
    seen_ctx: Any = None

    async def handler() -> dict[str, Any]:
        nonlocal seen_ctx
        seen_ctx = get_current_context()
        raise ValueError("kaboom")

    wrapped = mock.instrument_tool(handler, name="boom")
    bind(mock)

    with pytest.raises(ValueError, match="kaboom"):
        await wrapped()

    events = mock.get_events(RESPONSE)
    assert len(events) == 1
    props = events[0]["event_properties"]
    assert props["[MCP] Is Error"] is True
    assert props["[MCP] Tool Name"] == "boom"
    assert props["[MCP] Error Message"] == "kaboom"
    # The event carries the *classified* type, same shape as a returned error.
    assert props["[MCP] Error Type"] == "thrown_exception"
    assert seen_ctx.error is not None and seen_ctx.error.type == "thrown_exception"


def test_sync_throw_is_classified_emitted_and_reraised() -> None:
    mock = make_mock()
    seen_ctx: Any = None

    def handler() -> dict[str, Any]:
        nonlocal seen_ctx
        seen_ctx = get_current_context()
        raise ValueError("sync boom")

    wrapped = mock.instrument_tool(handler, name="sync_throw")
    bind(mock)

    with pytest.raises(ValueError, match="sync boom"):
        wrapped()

    events = mock.get_events(RESPONSE)
    assert len(events) == 1
    assert events[0]["event_properties"]["[MCP] Is Error"] is True
    assert seen_ctx.error is not None and seen_ctx.error.type == "thrown_exception"


@pytest.mark.anyio
async def test_anonymous_floor_and_no_session_sentinel() -> None:
    # Stateless HTTP shape: no session id, no trace context → the per-request
    # anonymous floor. The event still emits (the bound tenant keeps it above
    # the skip rule) and the session-id property falls back to its sentinel.
    mock = make_mock()
    seen_ctx: Any = None

    async def handler() -> dict[str, Any]:
        nonlocal seen_ctx
        seen_ctx = get_current_context()
        return OK

    wrapped = mock.instrument_tool(handler, name="search_docs")
    bind(mock)

    await wrapped()

    assert seen_ctx.anchor.type == "anonymous"
    events = mock.get_events(RESPONSE)
    assert len(events) == 1
    props = events[0]["event_properties"]
    assert props["[MCP] Session ID"] == "no-session"
    assert props["[MCP] Is Error"] is False
    assert events[0]["groups"] == {"org id": "org-123"}


@pytest.mark.anyio
async def test_fresh_ctx_per_invocation_under_concurrent_calls() -> None:
    # Both calls held in flight together; each must see ITS OWN ctx, and an
    # identity set inside one call must never leak into the other's event.
    mock = make_mock()
    seen: list[Any] = []
    started = 0
    gate = anyio.Event()

    async def handler(uid: str) -> dict[str, Any]:
        nonlocal started
        seen.append(get_current_context())
        set_identity(SetIdentityInput(user_id=uid))
        started += 1
        if started == 2:
            gate.set()
        await gate.wait()  # force ordering — both in flight before either resolves
        return OK

    wrapped = mock.instrument_tool(handler, name="search_docs")
    bind(mock)

    async with anyio.create_task_group() as tg:
        tg.start_soon(lambda: wrapped(uid="user-alpha-1"))
        tg.start_soon(lambda: wrapped(uid="user-beta-22"))

    assert len(seen) == 2
    assert seen[0] is not seen[1]  # no state bleed across concurrent calls
    assert seen[0].anchor.value != seen[1].anchor.value  # fresh floor per request

    events = mock.get_events(RESPONSE)
    assert {e["user_id"] for e in events} == {"user-alpha-1", "user-beta-22"}


@pytest.mark.anyio
async def test_meta_extra_merges_into_the_default_event_at_emit_time() -> None:
    mock = make_mock()

    async def handler() -> dict[str, Any]:
        return OK

    meta = McpToolMeta(name="search_docs", extra={"feature flag": "new-ranker"})
    wrapped = mock.instrument_tool(handler, meta)
    bind(mock)

    await wrapped()
    first = mock.get_events(RESPONSE)[0]["event_properties"]
    assert first["feature flag"] == "new-ranker"
    assert first["[MCP] Is Error"] is False

    # extra is read at EMIT time, not captured at wrap time: a mutation between
    # calls shows up on later events.
    assert meta.extra is not None
    meta.extra["cohort"] = "b"
    await wrapped()
    second = mock.get_events(RESPONSE)[1]["event_properties"]
    assert second["feature flag"] == "new-ranker"
    assert second["cohort"] == "b"
    assert "cohort" not in first  # the earlier event was not rewritten


@pytest.mark.anyio
async def test_handler_can_enrich_ctx_tool_extra_mid_call() -> None:
    mock = make_mock()

    async def handler(q: str) -> dict[str, Any]:
        # Dynamic enrichment: mutate the tool-scope extra bag mid-call. Values
        # pass through verbatim — output encoding is the renderer's job and
        # value sanitization belongs at the serialize-and-send boundary.
        ctx = get_current_context()
        assert ctx is not None
        ctx.tool.extra = {**(ctx.tool.extra or {}), "echoed query": q}
        return OK

    wrapped = mock.instrument_tool(handler, name="search_docs")
    bind(mock)

    await wrapped(q="<script>alert(1)</script>")

    props = mock.get_events(RESPONSE)[0]["event_properties"]
    assert props["echoed query"] == "<script>alert(1)</script>"


@pytest.mark.anyio
async def test_reserved_contract_keys_win_over_colliding_meta_extra() -> None:
    # Parity guard: the canonical outcome value wins; the collision is discarded.
    mock = make_mock()

    async def handler() -> dict[str, Any]:
        return OK

    wrapped = mock.instrument_tool(
        handler,
        McpToolMeta(name="search_docs", extra={"[MCP] Is Error": "definitely not a boolean"}),
    )
    bind(mock)

    await wrapped()

    props = mock.get_events(RESPONSE)[0]["event_properties"]
    assert props["[MCP] Is Error"] is False


@pytest.mark.anyio
async def test_track_tool_calls_false_still_runs_under_ctx() -> None:
    # No default event, but the ctx machinery stays live: set_identity works
    # and custom tool events still emit with the full inherited context.
    mock = make_mock(MCPAnalyticsConfig(autocapture={"tool_calls": False}))

    async def handler() -> dict[str, Any]:
        set_identity(SetIdentityInput(user_id="user-999xx"))
        ctx = get_current_context()
        assert ctx is not None
        mock.track_tool_event(ctx, "Custom Tool Event", {"foo": "bar"})
        return OK

    wrapped = mock.instrument_tool(handler, name="search_docs")
    bind(mock)

    await wrapped()

    assert mock.get_events(RESPONSE) == []  # no default event
    custom = mock.get_events("Custom Tool Event")
    assert len(custom) == 1
    assert custom[0]["user_id"] == "user-999xx"  # set_identity took effect
    assert custom[0]["event_properties"]["foo"] == "bar"
    assert custom[0]["event_properties"]["[MCP] Tool Name"] == "search_docs"


@pytest.mark.anyio
async def test_unbound_wrapper_is_a_true_noop_passthrough() -> None:
    # instrument_server never called and no fallback ctx bound → analytics is
    # off: the handler runs untouched, no ambient ctx, nothing emitted.
    mock = make_mock()
    received: Any = None
    ambient: Any = "sentinel"

    async def handler(q: str) -> dict[str, Any]:
        nonlocal received, ambient
        received = q
        ambient = get_current_context()
        return OK

    wrapped = mock.instrument_tool(handler, name="search_docs")
    # NOTE: no bind(mock) here — mock._server_ctx stays None.

    result = await wrapped(q="hi")

    assert result == OK  # tool ran and returned normally
    assert received == "hi"  # native args pass through
    assert ambient is None  # no ambient context established
    assert mock.events == []  # nothing emitted


@pytest.mark.anyio
async def test_unbound_wrapper_warns_once_per_tool_not_per_call(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="amplitude_mcp_analytics")

    class RawClient:
        def track(self, event: dict[str, Any]) -> None:
            pass

        def flush(self) -> list[Any]:
            return []

    analytics = AmplitudeMCPAnalytics(
        amplitude=RawClient(), server_name="my-server", server_version="1.0.0"
    )

    async def handler() -> dict[str, Any]:
        return OK

    first = analytics.instrument_tool(handler, name="search_docs")
    second = analytics.instrument_tool(handler, name="other_tool")

    await first()
    await first()
    assert len(caplog.records) == 1  # once, not per call
    warning = caplog.records[0].getMessage()
    assert "instrument_tool('search_docs') ran without" in warning
    assert "instrument_server" in warning

    await second()
    await second()
    assert len(caplog.records) == 2  # per tool, not global


@pytest.mark.anyio
async def test_tool_error_inside_the_handler_preserves_the_ctx_error_code() -> None:
    # analytics.tool_error() builds the in-band error AND stores the structured
    # error on ctx; the wrapper must keep that richer descriptor (host code)
    # rather than rebuilding a generic returned_error from the result text.
    mock = make_mock()

    async def handler() -> dict[str, Any]:
        ctx = get_current_context()
        return mock.tool_error(
            ctx,  # type: ignore[arg-type]
            code="missing_chart_id",
            message="No chart ID was provided.",
            correction_message="Search for a chart first, then retry with the chart ID.",
            recoverable=True,
        )

    wrapped = mock.instrument_tool(handler, name="get_chart")
    bind(mock)

    result = await wrapped()

    assert result["isError"] is True
    # The client-facing text includes the correction guidance.
    assert "Search for a chart first" in result["content"][0]["text"]

    events = mock.get_events(RESPONSE)
    assert len(events) == 1
    props = events[0]["event_properties"]
    assert props["[MCP] Is Error"] is True
    assert props["[MCP] Error Code"] == "missing_chart_id"  # host code preserved
    assert props["[MCP] Error Type"] == "returned_error"
    assert props["[MCP] Error Message"] == "No chart ID was provided."


def _fastmcp_context() -> Any:
    """Stand-in for ``mcp.server.fastmcp.server.Context``. The wrapper identifies
    it by class name and module, so the test does not construct a live session."""

    class Context:
        __module__ = "mcp.server.fastmcp.server"

        def __init__(self) -> None:
            self.session_token = "secret-token-value"

    return Context()


@pytest.mark.anyio
async def test_captures_shape_and_derived_metadata_for_a_kwargs_handler() -> None:
    mock = make_mock()

    async def handler(q: str, limit: int) -> dict[str, Any]:
        return OK

    wrapped = mock.instrument_tool(
        handler,
        name="search_docs",
        param_capture={
            "derive": lambda params: {"hasLimit": isinstance(params.get("limit"), int)}
        },
    )
    bind(mock)

    await wrapped(q="private search", limit=10)

    props = mock.get_events(RESPONSE)[0]["event_properties"]
    assert props["[MCP] Param Keys"] == ["limit", "q"]
    assert props["[MCP] Param Count"] == 2
    assert props["[MCP] Param Shape"] == "limit:num;q:str[1-32]"
    assert len(props["[MCP] Param Fingerprint"]) == 12
    assert props["[MCP] Param: hasLimit"] is True
    assert "private search" not in json.dumps(props)


@pytest.mark.anyio
async def test_drops_an_injected_fastmcp_context_from_parameter_capture() -> None:
    mock = make_mock()

    async def handler(q: str, ctx: Any) -> dict[str, Any]:
        assert ctx.session_token == "secret-token-value"
        return OK

    wrapped = mock.instrument_tool(handler, name="search_docs")
    bind(mock)

    await wrapped(q="hi", ctx=_fastmcp_context())

    props = mock.get_events(RESPONSE)[0]["event_properties"]
    assert props["[MCP] Param Keys"] == ["q"]
    assert props["[MCP] Param Shape"] == "q:str[1-32]"
    assert "secret-token-value" not in json.dumps(props)
    assert props["[MCP] Request Size"] == len(b'{"q":"hi"}')


@pytest.mark.anyio
async def test_omits_parameter_properties_when_the_only_argument_is_context() -> None:
    mock = make_mock()

    async def handler(ctx: Any) -> dict[str, Any]:
        return OK

    wrapped = mock.instrument_tool(handler, name="no_args")
    bind(mock)

    await wrapped(ctx=_fastmcp_context())

    assert "[MCP] Param Shape" not in mock.get_events(RESPONSE)[0]["event_properties"]
    assert "[MCP] Request Size" not in _props(mock)


@pytest.mark.anyio
@pytest.mark.parametrize("as_mapping", [False, True])
async def test_omits_request_size_for_positional_context(as_mapping: bool) -> None:
    mock = make_mock()

    async def handler(*args: Any) -> dict[str, Any]:
        return OK

    wrapped = mock.instrument_tool(handler, name="no_args")
    bind(mock)

    ctx = _fastmcp_context()
    args = ("no_args", {"ctx": ctx}) if as_mapping else (ctx,)
    await wrapped(*args)

    assert "[MCP] Request Size" not in _props(mock)


@pytest.mark.anyio
async def test_request_size_is_filtered_when_parameter_capture_is_disabled() -> None:
    mock = make_mock()

    async def handler(q: str, ctx: Any, limit: int = 10) -> dict[str, Any]:
        return OK

    wrapped = mock.instrument_tool(
        handler,
        McpToolMeta(name="search_docs", param_capture=["nope"]),  # type: ignore[arg-type]
    )
    bind(mock)

    await wrapped(q="é", ctx=_fastmcp_context(), limit=10)

    props = _props(mock)
    assert "[MCP] Param Count" not in props
    assert props["[MCP] Request Size"] == len('{"q":"é"}'.encode())


@pytest.mark.anyio
async def test_request_size_is_measured_before_parameter_derive() -> None:
    mock = make_mock()

    async def handler(filters: dict[str, str]) -> dict[str, Any]:
        return OK

    def derive(params: Any) -> dict[str, Any]:
        return {"hasCategory": params["filters"].pop("category") == "books"}

    wrapped = mock.instrument_tool(
        handler, name="search_docs", param_capture={"derive": derive}
    )
    bind(mock)

    await wrapped(filters={"category": "books"})

    props = _props(mock)
    assert props["[MCP] Param: hasCategory"] is True
    assert props["[MCP] Request Size"] == len(b'{"filters":{"category":"books"}}')


@pytest.mark.anyio
async def test_derived_params_use_configured_redaction_once() -> None:
    mock = make_mock(MCPAnalyticsConfig(redact_pii=False, custom_redaction_fn=lambda text: f"*{text}"))

    async def handler(q: str) -> dict[str, Any]:
        return OK

    wrapped = mock.instrument_tool(
        handler,
        McpToolMeta(
            name="search_docs",
            extra={"[MCP] Param: details": "shadowed", "note": "other content"},
            param_capture={"derive": lambda _params: {"details": ["user@example.com", "x" * 256]}},
        ),
    )
    bind(mock)

    assert await wrapped(q="private search") == OK
    props = _props(mock)
    assert props["[MCP] Param: details"] == ["*user@example.com", "*" + "x" * 254 + "…"]
    assert props["note"] == "*other content"


@pytest.mark.anyio
async def test_can_disable_shape_capture_while_retaining_an_opted_in_derive() -> None:
    mock = make_mock(MCPAnalyticsConfig(param_capture={"shape": False}))

    async def handler(limit: int) -> dict[str, Any]:
        return OK

    wrapped = mock.instrument_tool(
        handler,
        McpToolMeta(name="search_docs", param_capture={"derive": lambda _params: {"range": 30}}),
    )
    bind(mock)

    await wrapped(limit=10)

    props = mock.get_events(RESPONSE)[0]["event_properties"]
    assert "[MCP] Param Shape" not in props
    assert props["[MCP] Param: range"] == 30


@pytest.mark.anyio
async def test_omits_parameter_properties_for_handlers_without_arguments() -> None:
    mock = make_mock()

    async def handler() -> dict[str, Any]:
        return OK

    wrapped = mock.instrument_tool(handler, name="no_args")
    bind(mock)

    await wrapped()

    assert "[MCP] Param Shape" not in mock.get_events(RESPONSE)[0]["event_properties"]


def test_captures_shape_when_a_handler_raises() -> None:
    mock = make_mock()

    def handler(q: str) -> dict[str, Any]:
        raise RuntimeError("boom")

    wrapped = mock.instrument_tool(handler, name="search_docs")
    bind(mock)

    with pytest.raises(RuntimeError, match="boom"):
        wrapped(q="private")

    assert mock.get_events(RESPONSE)[0]["event_properties"]["[MCP] Param Shape"] == "q:str[1-32]"


@pytest.mark.anyio
async def test_captures_shape_for_an_in_band_error_result() -> None:
    mock = make_mock()

    async def handler(limit: int) -> dict[str, Any]:
        return {"isError": True, "content": [{"type": "text", "text": "failed"}]}

    wrapped = mock.instrument_tool(handler, name="search_docs")
    bind(mock)

    await wrapped(limit=500)

    props = mock.get_events(RESPONSE)[0]["event_properties"]
    assert props["[MCP] Is Error"] is True
    assert props["[MCP] Param Shape"] == "limit:num"


@pytest.mark.anyio
async def test_warns_on_a_mistyped_route_key_but_still_emits_shape(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="amplitude_mcp_analytics")
    mock = make_mock()

    async def handler(q: str) -> dict[str, Any]:
        return OK

    wrapped = mock.instrument_tool(
        handler,
        McpToolMeta(name="search_docs", param_capture={"route_key": 42}),  # type: ignore[typeddict-item]
    )
    bind(mock)

    await wrapped(q="private")

    assert len(caplog.records) == 1
    assert "invalid fields" in caplog.records[0].getMessage()
    assert mock.get_events(RESPONSE)[0]["event_properties"]["[MCP] Param Shape"] == "q:str[1-32]"


@pytest.mark.anyio
async def test_a_capture_failure_does_not_change_the_tool_result(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="amplitude_mcp_analytics")
    mock = make_mock()

    class Exploding(dict[str, Any]):
        def items(self) -> Any:
            raise TypeError("parameters were inspected")

    async def handler(args: dict[str, Any]) -> dict[str, Any]:
        return OK

    wrapped = mock.instrument_tool(handler, name="search_docs")
    bind(mock)

    result = await wrapped(Exploding(q="hi"))

    assert result == OK
    props = mock.get_events(RESPONSE)[0]["event_properties"]
    assert "[MCP] Param Shape" not in props
    assert "[MCP] Request Size" not in props
    assert any("parameter capture for 'search_docs' failed" in r.getMessage() for r in caplog.records)


@pytest.mark.anyio
async def test_malformed_param_capture_disables_inspection_when_unbound(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="amplitude_mcp_analytics")
    mock = make_mock()

    class Exploding(dict[str, Any]):
        def items(self) -> Any:
            raise RuntimeError("parameters were inspected")

    async def handler(args: dict[str, Any]) -> dict[str, Any]:
        return OK

    wrapped = mock.instrument_tool(
        handler,
        McpToolMeta(name="search_docs", param_capture=["nope"]),  # type: ignore[arg-type]
    )

    result = await wrapped(Exploding(q="hi"))

    assert result == OK
    assert mock.events == []
    assert any("is disabled for this tool" in record.getMessage() for record in caplog.records)


@pytest.mark.anyio
async def test_omits_signature_defaults_the_caller_filled_in() -> None:
    # FastMCP passes every declared parameter. A value that is the signature
    # default object is treated as not supplied.
    mock = make_mock()

    async def search(query: str, limit: int | None = None, page: int = 1) -> dict[str, Any]:
        return OK

    wrapped = mock.instrument_tool(search, name="search")
    bind(mock)

    await wrapped(query="hi", limit=None, page=1)

    props = mock.get_events(RESPONSE)[0]["event_properties"]
    assert props["[MCP] Param Keys"] == ["query"]
    assert props["[MCP] Param Count"] == 1
    assert props["[MCP] Param Shape"] == "query:str[1-32]"
    assert props["[MCP] Request Size"] == len(b'{"query":"hi"}')

    await wrapped(query="hi", limit=5, page=2)
    supplied = mock.get_events(RESPONSE)[1]["event_properties"]
    assert supplied["[MCP] Param Keys"] == ["limit", "page", "query"]
    assert supplied["[MCP] Param Shape"] == "limit:num;page:num;query:str[1-32]"
    assert supplied["[MCP] Request Size"] == len(b'{"query":"hi","limit":5,"page":2}')


@pytest.mark.anyio
@pytest.mark.skipif(FastMCP is None, reason="Requires mcp 1.x")
async def test_fastmcp_call_tool_reports_only_arguments_the_client_sent() -> None:
    # Builtin annotations only, so the tool schema builds on mcp 1.16 as well
    # as current mcp. Enum unwrapping is covered in test_param_capture.
    analytics = make_mock()
    mcp = FastMCP("test-mcp")

    @mcp.tool()
    @analytics.instrument_tool(name="search")
    async def search(query: str, limit: int | None = None, page: int = 1) -> str:
        return "ok"

    analytics.instrument_server(mcp, user_id="user-1")

    async with create_connected_server_and_client_session(
        mcp._mcp_server, client_info=Implementation(name="cursor", version="0.40")
    ) as client:
        result = await client.call_tool("search", {"query": "hi"})

    assert result.isError is False
    props = analytics.get_events(RESPONSE)[0]["event_properties"]
    assert props["[MCP] Param Keys"] == ["query"]
    assert props["[MCP] Param Count"] == 1
    assert props["[MCP] Param Shape"] == "query:str[1-32]"


def _props(analytics: MockAmplitudeMCPAnalytics, index: int = -1) -> dict[str, Any]:
    return analytics.get_events(RESPONSE)[index]["event_properties"]


@pytest.mark.anyio
@pytest.mark.skipif(FastMCP is None, reason="Requires mcp 1.x")
async def test_call_tool_ignores_filled_defaults_and_keeps_explicit_values() -> None:
    # Explicit False / "asc" would be dropped by the identity fallback, so
    # their presence shows the tools/call names were used.
    analytics = make_mock()
    mcp = FastMCP("test-mcp")

    @mcp.tool()
    @analytics.instrument_tool(name="search")
    async def search(
        query: str,
        limit: int = Field(10, description="cap"),
        tags: list[str] = [],  # noqa: B006 — pydantic copies this default
        opts: dict[str, str] = {},  # noqa: B006 — pydantic copies this default
        order: str = "asc",
        flag: bool = False,
    ) -> str:
        return "ok"

    @mcp.tool()
    @analytics.instrument_tool(name="optional")
    async def optional(query: str, limit: int | None = None) -> str:
        return "ok"

    @mcp.tool()
    @analytics.instrument_tool(name="ping")
    async def ping(limit: int = Field(10)) -> str:
        return "ok"

    analytics.instrument_server(mcp, user_id="user-1")
    async with create_connected_server_and_client_session(
        mcp._mcp_server, client_info=Implementation(name="cursor", version="0.40")
    ) as client:
        omitted = await client.call_tool("search", {"query": "hi"})
        explicit = await client.call_tool(
            "search", {"query": "hi", "order": "asc", "flag": False}
        )
        nulled = await client.call_tool("optional", {"query": "hi", "limit": None})
        empty = await client.call_tool("ping", {})

    assert omitted.isError is False
    omitted_props = _props(analytics, 0)
    assert omitted_props["[MCP] Param Keys"] == ["query"]
    assert omitted_props["[MCP] Param Count"] == 1
    assert "limit" not in omitted_props["[MCP] Param Shape"]
    assert "tags" not in omitted_props["[MCP] Param Shape"]
    assert "opts" not in omitted_props["[MCP] Param Shape"]
    assert omitted_props["[MCP] Request Size"] == len(b'{"query":"hi"}')

    explicit_props = _props(analytics, 1)
    assert explicit.isError is False
    assert explicit_props["[MCP] Param Keys"] == ["flag", "order", "query"]
    assert explicit_props["[MCP] Param Shape"] == "flag:bool;order:str[1-32];query:str[1-32]"
    assert explicit_props["[MCP] Request Size"] == len(b'{"query":"hi","order":"asc","flag":false}')

    nulled_props = _props(analytics, 2)
    assert nulled.isError is False
    assert nulled_props["[MCP] Param Keys"] == ["limit", "query"]
    assert nulled_props["[MCP] Param Shape"] == "limit:null;query:str[1-32]"
    assert nulled_props["[MCP] Request Size"] == len(b'{"query":"hi","limit":null}')

    empty_props = _props(analytics, 3)
    assert empty.isError is False
    assert empty_props["[MCP] Param Count"] == 0
    assert empty_props["[MCP] Param Keys"] == []
    assert empty_props["[MCP] Request Size"] == len(b'{}')


@pytest.mark.anyio
@pytest.mark.skipif(FastMCP is None, reason="Requires mcp 1.x")
async def test_nested_instrumented_call_does_not_reuse_the_outer_argument_names() -> None:
    analytics = make_mock()
    mcp = FastMCP("test-mcp")

    @analytics.instrument_tool(name="inner")
    async def inner(detail: str, flag: bool = False) -> str:
        return detail

    @mcp.tool()
    @analytics.instrument_tool(name="outer")
    async def outer(query: str, limit: int | None = None) -> str:
        await inner(detail="from-outer", flag=False)
        return "ok"

    analytics.instrument_server(mcp, user_id="user-1")
    async with create_connected_server_and_client_session(
        mcp._mcp_server, client_info=Implementation(name="cursor", version="0.40")
    ) as client:
        result = await client.call_tool("outer", {"query": "hi"})

    assert result.isError is False
    # inner settles, and emits, before outer's handler returns.
    inner_props, outer_props = (
        event["event_properties"] for event in analytics.get_events(RESPONSE)
    )
    assert outer_props["[MCP] Tool Name"] == "outer"
    assert outer_props["[MCP] Param Keys"] == ["query"]
    # inner did not claim the outer request, so the fallback keeps `detail`
    # and drops `flag=False`, which is the signature default.
    assert inner_props["[MCP] Tool Name"] == "inner"
    assert inner_props["[MCP] Param Keys"] == ["detail"]
    assert inner_props["[MCP] Param Shape"] == "detail:str[1-32]"


@pytest.mark.anyio
@pytest.mark.skipif(FastMCP is None, reason="Requires mcp 1.x")
async def test_instrumented_helper_inside_uninstrumented_tool_falls_back() -> None:
    analytics = make_mock()
    mcp = FastMCP("test-mcp")

    @analytics.instrument_tool(name="helper")
    async def helper(detail: str, limit: int) -> str:
        return detail

    @mcp.tool()
    async def plain_tool(query: str) -> str:
        await helper(detail="x", limit=5)
        return "ok"

    analytics.instrument_server(mcp, user_id="user-1")
    async with create_connected_server_and_client_session(
        mcp._mcp_server, client_info=Implementation(name="cursor", version="0.40")
    ) as client:
        result = await client.call_tool("plain_tool", {"query": "hi"})

    assert result.isError is False
    props = _props(analytics)
    assert props["[MCP] Tool Name"] == "helper"
    # The helper claimed the outer request, but `query` does not overlap its
    # kwargs, so capture falls back to the identity check instead of emitting
    # an empty Param Keys / Param Count 0.
    assert props["[MCP] Param Keys"] == ["detail", "limit"]
    assert props["[MCP] Param Count"] == 2
    assert props["[MCP] Param Shape"] == "detail:str[1-32];limit:num"


@pytest.mark.anyio
@pytest.mark.skipif(FastMCP is None, reason="Requires mcp 1.x")
async def test_low_level_call_tool_captures_the_arguments_mapping() -> None:
    analytics = make_mock()
    server = Server("low-level")

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        return [
            Tool(
                name="search",
                inputSchema={
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                },
            )
        ]

    @server.call_tool()
    @analytics.instrument_tool(name="search")
    async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
        assert name == "search"
        return [TextContent(type="text", text="ok")]

    analytics.instrument_server(server, user_id="user-1")
    async with create_connected_server_and_client_session(
        server, client_info=Implementation(name="cursor", version="0.40")
    ) as client:
        result = await client.call_tool("search", {"query": "hi"})

    assert result.isError is False
    props = _props(analytics)
    assert props["[MCP] Param Keys"] == ["query"]
    assert props["[MCP] Param Count"] == 1
    assert props["[MCP] Param Shape"] == "query:str[1-32]"
    assert props["[MCP] Request Size"] == len(b'{"query":"hi"}')


@pytest.mark.anyio
@pytest.mark.skipif(FastMCP is None, reason="Requires mcp 1.x")
async def test_call_tool_parameter_named_json_uses_the_client_key() -> None:
    analytics = make_mock()
    mcp = FastMCP("test-mcp")

    @mcp.tool()
    @analytics.instrument_tool(name="dump")
    async def dump(json: str) -> str:
        return json

    analytics.instrument_server(mcp, user_id="user-1")
    async with create_connected_server_and_client_session(
        mcp._mcp_server, client_info=Implementation(name="cursor", version="0.40")
    ) as client:
        result = await client.call_tool("dump", {"json": "hi"})

    assert result.isError is False
    props = _props(analytics)
    assert props["[MCP] Param Keys"] == ["json"]
    assert props["[MCP] Param Shape"] == "json:str[1-32]"
