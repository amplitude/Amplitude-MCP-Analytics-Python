"""Construction of the MCP context. Caller-supplied values win; unset fields
fall back to the anonymous floor (anonymous identity/anchor)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..errors import McpToolError
from .types import (
    McpAnchor,
    McpClientInfo,
    McpCorrelation,
    McpIdentity,
    McpRequestInfo,
    McpServerContext,
    McpServerInfo,
    McpTenant,
    McpToolContext,
    McpToolMeta,
    McpTransport,
)

__all__ = ["create_server_context", "create_tool_context"]


def create_server_context(
    *,
    server: McpServerInfo,
    transport: McpTransport,
    tenant: McpTenant | None = None,
    identity: McpIdentity | None = None,
    anchor: McpAnchor | None = None,
    protocol_version: str | None = None,
    client: McpClientInfo | None = None,
    client_capabilities: list[str] | None = None,
    auth_type: str | None = None,
    oauth_scopes: list[str] | None = None,
    oauth_resource: str | None = None,
    extra: dict[str, Any] | None = None,
    emit_anonymous_event: bool | None = None,
    sanitize_rationale: Callable[[str], str | None] | None = None,
    correlation: McpCorrelation | None = None,
) -> McpServerContext:
    """Build a server-scope context, flooring identity/anchor when unset.
    ``server`` and ``transport`` are required."""
    return McpServerContext(
        tenant=tenant,
        identity=identity if identity is not None else McpIdentity(resolved_from="anonymous"),
        anchor=anchor if anchor is not None else McpAnchor(type="anonymous", value=""),
        transport=transport,
        protocol_version=protocol_version,
        client=client,
        client_capabilities=client_capabilities,
        server=server,
        auth_type=auth_type,
        oauth_scopes=oauth_scopes,
        oauth_resource=oauth_resource,
        extra=extra,
        emit_anonymous_event=emit_anonymous_event,
        sanitize_rationale=sanitize_rationale,
        correlation=correlation,
    )


def create_tool_context(
    base: McpServerContext,
    tool: McpToolMeta,
    *,
    request: McpRequestInfo | None = None,
    error: McpToolError | None = None,
) -> McpToolContext:
    """Build a tool-scope context from a server context. The base is
    re-normalized through the anonymous floor (idempotent for an
    already-resolved context)."""
    floored = create_server_context(
        server=base.server,
        transport=base.transport,
        tenant=base.tenant,
        identity=base.identity,
        anchor=base.anchor,
        protocol_version=base.protocol_version,
        client=base.client,
        client_capabilities=base.client_capabilities,
        auth_type=base.auth_type,
        oauth_scopes=base.oauth_scopes,
        oauth_resource=base.oauth_resource,
        extra=base.extra,
        emit_anonymous_event=base.emit_anonymous_event,
        sanitize_rationale=base.sanitize_rationale,
        correlation=base.correlation,
    )
    return McpToolContext(
        tenant=floored.tenant,
        identity=floored.identity,
        anchor=floored.anchor,
        transport=floored.transport,
        protocol_version=floored.protocol_version,
        client=floored.client,
        client_capabilities=floored.client_capabilities,
        server=floored.server,
        auth_type=floored.auth_type,
        oauth_scopes=floored.oauth_scopes,
        oauth_resource=floored.oauth_resource,
        extra=floored.extra,
        emit_anonymous_event=floored.emit_anonymous_event,
        sanitize_rationale=floored.sanitize_rationale,
        correlation=floored.correlation,
        tool=tool,
        request=request,
        error=error,
    )
