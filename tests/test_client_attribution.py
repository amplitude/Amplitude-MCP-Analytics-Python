"""Run the same sanitized client signal fixtures as the Node SDK."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from amplitude_mcp_analytics import (
    McpClientInfo,
    McpIdentity,
    McpServerInfo,
    McpToolMeta,
    create_server_context,
    create_tool_context,
)
from amplitude_mcp_analytics.core.build_context import build_server_context
from amplitude_mcp_analytics.core.identity import ServerIdentity
from amplitude_mcp_analytics.testing import MockAmplitudeMCPAnalytics

_FIXTURES = json.loads(
    (Path(__file__).parent / "fixtures" / "client-attribution.json").read_text(encoding="utf-8")
)
_RAW_KEYS = {
    "[MCP] Client Name", "[MCP] Client Version", "[MCP] User Agent", "[MCP] Protocol Version",
}
_KEYS = _RAW_KEYS | {
    "[MCP] Client Name Source", "[MCP] Client Family", "[MCP] Client Surface",
    "[MCP] Client Family Source",
}
_REQUEST_FIXTURES = json.loads(
    (Path(__file__).parent / "fixtures" / "request-attribution.json").read_text(encoding="utf-8")
)
_FIELD_NAMES = {"nameSource": "name_source", "userAgent": "user_agent"}


@pytest.mark.parametrize("fixture", _FIXTURES, ids=[row["case"] for row in _FIXTURES])
def test_client_attribution_on_custom_events(fixture: dict) -> None:
    sdk = MockAmplitudeMCPAnalytics(server_name="sdk-test", server_version="1")
    raw = {_FIELD_NAMES.get(key, key): value for key, value in fixture["client"].items()}
    client = McpClientInfo(**raw)
    ctx = create_server_context(
        server=McpServerInfo(name="sdk-test"),
        transport="streamable-http",
        identity=McpIdentity(user_id="test-user", resolved_from="explicit"),
        client=client,
        protocol_version=fixture.get("protocolVersion"),
    )

    sdk.track_server_event(ctx, "server-custom")
    sdk.track_tool_event(create_tool_context(ctx, McpToolMeta(name="echo")), "tool-custom")

    assert len(sdk.events) == 2
    for event in sdk.events:
        props = event["event_properties"]
        assert {key: props[key] for key in _KEYS & props.keys()} == fixture["expected"]
    assert vars(client) == vars(McpClientInfo(**raw))


@pytest.mark.parametrize("fixture", _REQUEST_FIXTURES, ids=[row["case"] for row in _REQUEST_FIXTURES])
def test_synthetic_legacy_request_signals_on_custom_events(fixture: dict[str, Any]) -> None:
    sdk = MockAmplitudeMCPAnalytics(server_name="sdk-test", server_version="1")
    base = create_server_context(server=McpServerInfo(name="sdk-test"), transport="streamable-http")
    request_context = SimpleNamespace(
        meta=fixture.get("meta"), request=SimpleNamespace(headers=fixture.get("headers")),
    )
    host = fixture.get("host")
    ctx = build_server_context(
        base,
        request_context=request_context,
        server_identity=ServerIdentity(user_id="test-user"),
        resolve_client_info=(lambda _: host) if host is not None else None,
    )
    sdk.track_server_event(ctx, "server-custom")
    sdk.track_tool_event(create_tool_context(ctx, McpToolMeta(name="echo")), "tool-custom")

    assert len(sdk.events) == 2
    for event in sdk.events:
        props = event["event_properties"]
        assert {key: props[key] for key in _RAW_KEYS & props.keys()} == fixture["expected"]
