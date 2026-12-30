"""Pure mapper from the typed MCP ``ctx`` to Amplitude event payload fields.
This is the seam every emit site — ``track_server_event``, ``track_tool_event``,
and the default-event emitters — lowers through.

Per-tenant ``extra`` enrichment values are spread onto ``event_properties``
after the typed fields, so a host can surface domain values without a custom
emit path. Caller-supplied properties on the ``track_*`` methods always win
over both.
"""

from __future__ import annotations

from typing import Any

from ..context.client_attribution import client_name_source, client_string, resolve_client_family
from ..context.types import McpClientInfo, McpServerContext, McpToolContext
from ..core.identity import session_id_digest
from .constants import EVENT_PROPERTY_KEYS, NO_SESSION, UNKNOWN
from .sanitize_error_message import apply_sanitizer
from .types import AmplitudeFields, DefaultServerFields, DefaultToolFields

__all__ = ["ctx_to_amplitude_fields", "ctx_to_amplitude_fields_for_tool", "should_emit"]


def ctx_to_amplitude_fields(ctx: McpServerContext) -> AmplitudeFields:
    """Lower an :class:`McpServerContext` to the Amplitude payload fields
    shared by every event the SDK emits. Server-scope events consume this
    directly; tool-scope events go through
    :func:`ctx_to_amplitude_fields_for_tool` which extends the result."""
    client = ctx.client if ctx.client is not None else McpClientInfo()
    family, surface, family_source = resolve_client_family(client)
    event_fields: DefaultServerFields = {
        "session_id": (
            session_id_digest(ctx.anchor.value) if ctx.anchor.type == "session-id" else NO_SESSION
        ),
        "client_name": client_string(client.name) or UNKNOWN,
        "client_name_source": client_name_source(client),
        "client_family": family,
        "client_family_source": family_source,
        "server_name": ctx.server.name,
        "transport": ctx.transport,
        "anchor_type": ctx.anchor.type,
    }

    for key, value in (
        ("client_version", client_string(client.version)),
        ("user_agent", client_string(client.user_agent)),
        ("oauth_client_id", client_string(client.oauth_client_id)),
        ("oauth_scopes", ctx.oauth_scopes),
        ("oauth_resource", ctx.oauth_resource),
        ("client_surface", surface),
        ("protocol_version", client_string(ctx.protocol_version)),
    ):
        if value is not None:
            event_fields[key] = value
    if ctx.client_capabilities:
        event_fields["client_capabilities"] = ctx.client_capabilities
    if ctx.server.version is not None:
        event_fields["server_version"] = ctx.server.version
    if ctx.server.type is not None:
        event_fields["server_type"] = ctx.server.type
    if ctx.auth_type is not None:
        event_fields["auth_type"] = ctx.auth_type

    fields = AmplitudeFields(
        event_properties=event_fields,
        extra_properties=dict(ctx.extra) if ctx.extra else {},
    )
    if ctx.identity.user_id is not None:
        fields.user_id = ctx.identity.user_id
    if ctx.identity.device_id is not None:
        fields.device_id = ctx.identity.device_id
    if ctx.tenant is not None:
        fields.groups = {ctx.tenant.group_type: ctx.tenant.group_value}
    return fields


def ctx_to_amplitude_fields_for_tool(ctx: McpToolContext) -> AmplitudeFields:
    """Lower an :class:`McpToolContext` — adds the tool-scope properties on top
    of :func:`ctx_to_amplitude_fields`. Forward-compatible tool metadata
    (``tags``, ``category``) is read from ``ctx.tool.meta``."""
    base = ctx_to_amplitude_fields(ctx)
    fields: DefaultToolFields = {**base.event_properties, "tool_name": ctx.tool.name}

    if ctx.model_name is not None:
        fields["model_name"] = ctx.model_name
    if ctx.model_source is not None:
        fields["model_source"] = ctx.model_source
    if ctx.tool.owner is not None:
        fields["tool_owner"] = ctx.tool.owner
    tags = ctx.tool.meta.get("tags")
    if isinstance(tags, (list, tuple)) and len(tags) > 0:
        fields["tool_tags"] = list(tags)
    category = ctx.tool.meta.get("category")
    if isinstance(category, str) and len(category) > 0:
        fields["tool_category"] = category
    rationale = ctx.request.rationale if ctx.request is not None else None
    if isinstance(rationale, str) and len(rationale) > 0:
        # Both the default Tool Call Response event and tool-scope custom events
        # lower rationale here, so this is the single point `sanitize_rationale`
        # has to hold (fail-closed: a raise or a non-string drops the property).
        # `is not None`, not truthiness: the sanitizer contract omits the
        # property only on None/non-string/raise, so a deliberate `""`
        # replacement is emitted — same as `[MCP] Error Message`. A raw empty
        # rationale never reaches here (guarded above).
        sanitized = apply_sanitizer(rationale, ctx.sanitize_rationale)
        if sanitized is not None:
            fields["rationale"] = sanitized
    response_http_status = ctx.request.response_http_status if ctx.request is not None else None
    if isinstance(response_http_status, int):
        fields["response_http_status"] = response_http_status
    if ctx.correlation is not None and ctx.correlation.trace_id is not None:
        fields["trace_id"] = ctx.correlation.trace_id

    return AmplitudeFields(
        event_properties=fields,
        extra_properties={**base.extra_properties, **(ctx.tool.extra or {})},
        user_id=base.user_id,
        device_id=base.device_id,
        groups=base.groups,
    )


def reserved_fields_to_properties(fields: dict[str, Any]) -> dict[str, Any]:
    """Convert reserved fields to their wire property names via
    :data:`EVENT_PROPERTY_KEYS`. ``None`` fields are skipped. @internal"""
    out: dict[str, Any] = {}
    for key, value in fields.items():
        if value is None:
            continue
        wire_key = EVENT_PROPERTY_KEYS.get(key)
        if wire_key is not None:
            out[wire_key] = value
    return out


def should_emit(ctx: McpServerContext) -> bool:
    """Emit gate for the fully anonymous floor. When the subject resolved to
    the per-request anonymous floor (``resolved_from == 'anonymous'``) and
    there is no tenant, the event carries only a synthetic ``device_id`` that
    never recurs (a fresh id per request, no cross-call stitching). Emitting
    these by default inflates unique-user/device counts with noise, so they are
    dropped unless the consumer opts in via ``config.emit_anonymous_event``
    (stamped onto the ctx). Any non-anonymous subject or any tenant always
    emits."""
    if ctx.emit_anonymous_event:
        return True
    if ctx.identity.resolved_from == "anonymous" and ctx.tenant is None:
        return False
    return True
