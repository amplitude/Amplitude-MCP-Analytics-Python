"""Custom event emitters — ``analytics.track_server_event(ctx, name, props)``
and ``analytics.track_tool_event(ctx, name, props)``.

Inherit every cross-cutting property from ``ctx`` (identity, tenant, client,
server, auth, transport, etc.) so the caller only specifies the event-specific
delta. Caller-supplied ``properties`` win on collision; emit failures are
swallowed (best-effort) and logged via the configured logger. Pass
``TrackEventOptions(drop_extra_props=True)`` to omit the ``ctx.extra`` bag.
Free-form strings are redacted before delivery; reserved dimension fields
are not.
"""

from __future__ import annotations

from typing import Any

from ..context.types import McpServerContext, McpToolContext
from ..core.privacy import PrivacyConfig
from ..types import AmplitudeClientLike, AmplitudeEvent
from ..utils.logger import get_logger
from .ctx_to_properties import (
    ctx_to_amplitude_fields,
    ctx_to_amplitude_fields_for_tool,
    reserved_fields_to_properties,
    should_emit,
)
from .redact_event_properties import redact_freeform_properties, resolve_event_privacy
from .types import AmplitudeFields, TrackEventOptions

__all__ = ["track_server_event", "track_tool_event"]


def _emit(
    amplitude: AmplitudeClientLike,
    fields: AmplitudeFields,
    event_name: str,
    properties: dict[str, Any] | None,
    options: TrackEventOptions | None,
    privacy: PrivacyConfig,
    derived_params: dict[str, Any] | None = None,
) -> None:
    merged = {
        **reserved_fields_to_properties(fields.event_properties),
        **({} if options is not None and options.drop_extra_props else fields.extra_properties),
        **(properties or {}),
        **(derived_params or {}),
    }
    event: AmplitudeEvent = {
        "event_type": event_name,
        "event_properties": redact_freeform_properties(merged, privacy, derived_params),
    }
    if fields.user_id is not None:
        event["user_id"] = fields.user_id
    if fields.device_id is not None:
        event["device_id"] = fields.device_id
    if fields.groups is not None:
        event["groups"] = fields.groups
    amplitude.track(event)


def track_server_event(
    amplitude: AmplitudeClientLike,
    ctx: McpServerContext,
    event_name: str,
    properties: dict[str, Any] | None = None,
    options: TrackEventOptions | None = None,
) -> None:
    """Emit a server-scope custom event, inheriting the ctx's reserved
    properties. Property precedence (last wins): reserved < ``ctx.extra`` <
    caller ``properties``. Free-form strings in the merged bag are redacted
    before delivery; reserved dimension fields are not. Drops silently under
    the identity/tenant skip rule and on client error (best-effort).

    Standalone redaction fields on ``options`` are compiled before that
    best-effort boundary: an invalid pattern or a non-callable
    ``custom_redaction_fn`` raises ``ConfigurationError``.
    """
    privacy = resolve_event_privacy(options)
    if not should_emit(ctx):
        return
    try:
        _emit(
            amplitude,
            ctx_to_amplitude_fields(ctx),
            event_name,
            properties,
            options,
            privacy,
        )
    except Exception as err:  # noqa: BLE001 — best-effort telemetry, never raises
        get_logger().warning(
            "track_server_event('%s') failed: %s", event_name, err
        )


def track_tool_event(
    amplitude: AmplitudeClientLike,
    ctx: McpToolContext,
    event_name: str,
    properties: dict[str, Any] | None = None,
    options: TrackEventOptions | None = None,
) -> None:
    """Emit a tool-scope custom event — same contract as
    :func:`track_server_event` plus the tool metadata and ``extra``."""
    _track_tool_event_with_derived_params(amplitude, ctx, event_name, properties, options)


def _track_tool_event_with_derived_params(
    amplitude: AmplitudeClientLike,
    ctx: McpToolContext,
    event_name: str,
    properties: dict[str, Any] | None,
    options: TrackEventOptions | None,
    derived_params: dict[str, Any] | None = None,
) -> None:
    privacy = resolve_event_privacy(options)
    if not should_emit(ctx):
        return
    try:
        _emit(
            amplitude,
            ctx_to_amplitude_fields_for_tool(ctx),
            event_name,
            properties,
            options,
            privacy,
            derived_params,
        )
    except Exception as err:  # noqa: BLE001 — best-effort telemetry, never raises
        get_logger().warning(
            "track_tool_event('%s') failed: %s", event_name, err
        )
