"""Main Amplitude MCP Analytics client for tracking MCP server activity.

Construct with either an API key (which initializes a fresh
``amplitude-analytics`` client under the hood) or a pre-built Amplitude client
owned by the host application. The server identity (``server_name``,
``server_version``) is required and is attached to every emitted event.
"""

from __future__ import annotations

import time
import weakref
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from .config import MCPAnalyticsConfig
from .context.client_attribution import explicit_name_source
from .context.factory import create_server_context
from .context.types import (
    ClientInfoResolver,
    IdentityResolver,
    McpAnchor,
    McpClientInfo,
    McpServerContext,
    McpServerInfo,
    McpTenant,
    McpToolContext,
    McpToolMeta,
    McpTransport,
    SetIdentityInput,
)
from .context.vars import get_current_context
from .context.vars import set_identity as _set_identity_on_ctx
from .context.vars import set_rationale as _set_rationale_on_ctx
from .core.build_context import build_server_context
from .core.delivery import (
    DeliveryClient,
    register_exit_hook,
    settle_unflushed_count,
)
from .core.elicitation import ElicitationOutcome
from .core.feedback_tool import (
    FeedbackToolDependencies,
    register_feedback_tool_on_server,
)
from .core.identity import ServerIdentity
from .core.mcp import (
    current_request_context,
    install_v2_observer,
    is_v2_server,
    lookup_registered_tool,
    unwrap_server,
)
from .core.run_wrapper import install_run_wrapper
from .core.serialize import byte_size, payload_byte_size
from .core.server_scope import ServerScope, current_server_scope
from .core.tool_call_hook import install_tool_call_hook, was_tool_call_dispatched
from .core.tool_call_rejection import classify_pre_dispatch_rejection
from .core.tools_list_hook import install_tools_list_hook
from .errors import (
    build_tool_error,
    classify_error,
    tool_error_result,
)
from .exceptions import ConfigurationError
from .tracking.events import (
    emit_session_ended,
    emit_session_initialized,
    emit_tool_call_rejected,
    emit_tools_listed,
)
from .tracking.events.elicitation import emit_elicitation_completed
from .tracking.instrument_tool import (
    InstrumentToolDependencies,
)
from .tracking.instrument_tool import (
    instrument_tool as _instrument_tool_factory,
)
from .tracking.track import track_server_event as _track_server_event
from .tracking.track import track_tool_event as _track_tool_event
from .tracking.types import TrackEventOptions
from .types import AmplitudeClientLike, AmplitudeEvent
from .utils.logger import get_logger

__all__ = ["AmplitudeMCPAnalytics"]

# Marks a server whose `run` we've already wrapped, to stay idempotent. Holds a
# weakref to the instrumenting client (never a strong one — the marker must not
# keep a client alive) so a second call can tell "same client, no-op" from
# "a different client is trying to take over". Stamped on BOTH views of a
# server (the FastMCP wrapper and its low-level `_mcp_server`), since either
# may be handed to instrument_server and they share one wrapped `run`.
_INSTRUMENTED_ATTR = "_amplitude_mcp_instrumented"
_BINDING_ATTR = "_amplitude_mcp_binding"


@dataclass
class _ServerBinding:
    tool_manager: Any | None


# `[MCP] Error Message` for `schema_validation` / `unrecognized` rejections, in
# place of SDK validation text that can quote raw tool arguments.
_FIXED_REJECTION_MESSAGE = "Tool call rejected before the tool ran"


class AmplitudeMCPAnalytics:
    """Amplitude analytics client for MCP servers.

    Example (API key)::

        analytics = AmplitudeMCPAnalytics(
            api_key=os.environ["AMPLITUDE_API_KEY"],
            server_name="my-mcp-server",
            server_version="1.0.0",
        )

    Example (reusing an existing Amplitude client)::

        from amplitude import Amplitude

        client = Amplitude("YOUR_KEY")
        analytics = AmplitudeMCPAnalytics(
            amplitude=client,
            server_name="my-mcp-server",
            server_version="1.0.0",
        )
    """

    def __init__(
        self,
        *,
        server_name: str,
        server_version: str,
        amplitude: AmplitudeClientLike | None = None,
        api_key: str | None = None,
        config: MCPAnalyticsConfig | None = None,
    ) -> None:
        if not server_name:
            raise ConfigurationError("AmplitudeMCPAnalytics: server_name is required")
        if not server_version:
            raise ConfigurationError("AmplitudeMCPAnalytics: server_version is required")
        if amplitude is not None and api_key is not None:
            raise ConfigurationError(
                "Provide either 'amplitude' or 'api_key'. If you are already using an "
                "Amplitude client, pass it via the 'amplitude' option. Only pass the "
                "api key if you want to initialize a new Amplitude client with a "
                "different api key."
            )

        raw_amplitude: AmplitudeClientLike
        if amplitude is not None:
            raw_amplitude = amplitude
            self._owns_client = False
        elif api_key is not None:
            # `amplitude-analytics` is a hard dependency, so this import is
            # guaranteed by installation; it stays inside the api_key branch so
            # importing this SDK never pulls the Amplitude client into a process
            # that only ever passes one in.
            from amplitude import Amplitude  # pyright: ignore[reportMissingImports]

            raw_amplitude = Amplitude(api_key)
            self._owns_client = True
        else:
            raise ConfigurationError(
                "AmplitudeMCPAnalytics: provide either an existing Amplitude instance "
                "via 'amplitude' or an API key via 'api_key'."
            )

        #: Logical name of the MCP server being instrumented.
        self.server_name = server_name
        #: Version string of the MCP server being instrumented.
        self.server_version = server_version
        self.config = config if config is not None else MCPAnalyticsConfig()
        #: Redaction policy applied to free-form event content at emit time,
        #: derived from ``config``. Threaded into every track* / default-event
        #: emit site. @internal
        self._privacy = self.config.to_privacy_config()

        # Wrap the raw client with the delivery hooks. Ordering is load-bearing
        # (see core/delivery.py): the dry-run gate sits outermost so dry-run
        # events are never counted as unflushed.
        self._amplitude: AmplitudeClientLike = DeliveryClient(
            raw_amplitude, self.config, on_tracked=self._on_tracked
        )
        register_exit_hook()

        # Events tracked since the last flush()/shutdown(); drives the
        # serverless exit warning.
        self._track_count_since_flush = 0

        # LAST-connected server scope — the fallback when a call runs outside a
        # dispatch frame (see core/server_scope.py). The authoritative
        # per-server state lives on each binding's ServerScope; these fields
        # only mirror the most recent one so single-server hosts and direct
        # handler invocation keep working. When unset, instrument_tool is a
        # no-op passthrough (warns once) and the handler runs untouched.
        self._server_ctx: McpServerContext | None = None
        # Identity from the most recent instrument_server(server, ...) — same
        # fallback role as _server_ctx.
        self._server_identity: ServerIdentity | None = None
        self._client_info_resolver: ClientInfoResolver | None = None

    def _on_tracked(self) -> None:
        self._track_count_since_flush += 1

    def _event_options(self, options: TrackEventOptions | None) -> TrackEventOptions:
        """Attach this client's redaction policy, keeping ``drop_extra_props``.

        The policy always comes from ``config``. @internal
        """
        return TrackEventOptions(
            drop_extra_props=options.drop_extra_props if options is not None else False,
            privacy=self._privacy,
        )

    def track(self, event: AmplitudeEvent) -> None:
        """Low-level passthrough to the underlying Amplitude client. @internal"""
        self._amplitude.track(event)

    def set_identity(
        self,
        identity: SetIdentityInput | None = None,
        *,
        user_id: str | None = None,
        device_id: str | None = None,
        tenant: McpTenant | None = None,
    ) -> None:
        """Set or override the subject identity on the current request's
        context. Must be called inside an instrumented tool handler (or a
        ``run_with_context`` block). This is the first step of the fallback
        chain and wins over all other identity sources.

        Takes bare keyword arguments, or a positional
        :class:`SetIdentityInput` (what an ``IdentityResolver`` returns) —
        never both.

        Example (inside a tool handler)::

            analytics.set_identity(
                user_id=my_auth.get_login_id(),
                tenant=McpTenant(group_type="org id", group_value=my_auth.get_org_id()),
            )
        """
        _set_identity_on_ctx(identity, user_id=user_id, device_id=device_id, tenant=tenant)

    def set_rationale(self, rationale: str) -> None:
        """Set the rationale ("why the agent called this tool") for the current
        tool invocation. Must be called inside an instrumented tool handler (or
        a ``run_with_context`` block), at any call depth. Emitted as the
        reserved ``[MCP] Rationale`` property on the default ``[MCP] Tool Call
        Response`` event and on every tool-scope custom event of the same
        invocation.

        The SDK never reads rationale out of tool inputs itself — where it
        lives (a tool argument, ``_meta``, a header, a derived value) is your
        convention, and rationale is content-bearing free text, so emitting it
        is an explicit opt-in. Truncated to 1000 characters; last write wins.
        """
        _set_rationale_on_ctx(rationale)

    def tool_error(
        self,
        ctx: McpToolContext | None,
        *,
        code: str,
        message: str,
        correction_message: str | None = None,
        recoverable: bool | None = None,
        retry_suggested: bool | None = None,
        http_status: int | None = None,
        fingerprint: str | None = None,
    ) -> dict[str, Any]:
        """Build a structured MCP error response and store the error on ``ctx``
        for telemetry. Returns a valid ``CallToolResult``-shaped dict with
        ``isError: true`` and a client-facing message that includes the
        correction guidance.

        When ``ctx`` is missing (e.g. called outside an instrumented handler,
        or ``get_current_context()`` returned ``None``), still returns the MCP
        error result for the client, but skips telemetry attachment and warns —
        never raises.

        Example::

            return analytics.tool_error(
                ctx,
                code="missing_chart_id",
                message="No chart ID was provided.",
                correction_message="Search for a chart first, then retry with the chart ID.",
                recoverable=True,
            )
        """
        error = build_tool_error(
            code=code,
            message=message,
            correction_message=correction_message,
            recoverable=recoverable,
            retry_suggested=retry_suggested,
            http_status=http_status,
            fingerprint=fingerprint,
        )
        if ctx is None:
            get_logger().warning(
                "tool_error('%s') called without a tool context; returning the MCP "
                "error result but skipping telemetry. Call it inside an instrumented "
                "tool handler (or pass the wrapper's ctx).",
                code,
            )
            return tool_error_result(error)
        ctx.error = error
        return tool_error_result(error)

    def track_server_event(
        self,
        ctx: McpServerContext,
        event_name: str,
        properties: dict[str, Any] | None = None,
        options: TrackEventOptions | None = None,
    ) -> None:
        """Emit a server-scope custom event. Inherits identity/tenant/session/
        client/server/auth/transport from ``ctx``; caller-supplied properties
        win on collision. Free-form strings are redacted before delivery.
        Drops silently when the event has neither an identity
        nor a tenant, and on underlying client failure — never raises."""
        _track_server_event(
            self._amplitude, ctx, event_name, properties, self._event_options(options)
        )

    def track_tool_event(
        self,
        ctx: McpToolContext,
        event_name: str,
        properties: dict[str, Any] | None = None,
        options: TrackEventOptions | None = None,
    ) -> None:
        """Emit a tool-scope custom event. Same contract as
        :meth:`track_server_event` plus the tool metadata inherited from the
        tool-scope ``ctx``."""
        _track_tool_event(
            self._amplitude, ctx, event_name, properties, self._event_options(options)
        )

    def feedback_dependencies(self) -> FeedbackToolDependencies:
        """Dependencies for the opt-in feedback tool, resolved per call the same
        way :meth:`instrument_tool` resolves the dispatching server. @internal"""
        return FeedbackToolDependencies(
            amplitude=self._amplitude,
            get_server_ctx=lambda: (
                current.ctx
                if (current := current_server_scope()) is not None
                else self._server_ctx
            ),
            get_server_identity=lambda: (
                current.identity
                if (current := current_server_scope()) is not None
                else self._server_identity
            ),
            get_scope_session_id=lambda: (
                current.captured_session_id
                if (current := current_server_scope()) is not None
                else None
            ),
            get_client_info_resolver=lambda: (
                current.resolve_client_info
                if (current := current_server_scope()) is not None
                else self._client_info_resolver
            ),
            get_identity_resolver=lambda: (
                current.identity_resolver
                if (current := current_server_scope()) is not None
                else None
            ),
            sanitize_error_message=self.config.sanitize_error_message,
            privacy=self._privacy,
            logger=get_logger(),
        )

    def register_feedback_tool(
        self,
        server: Any,
        *,
        name: str | None = None,
        capture_comment: bool = False,
        description: str | None = None,
    ) -> Any:
        """Register an opt-in ``submit_feedback`` tool on a FastMCP server.

        The agent calls it when the user reacts to a result from this server,
        and the handler emits ``[MCP] Feedback Submitted``.
        :meth:`instrument_server` does not do this — a server that never calls
        ``register_feedback_tool`` is unchanged.

        The call does not also emit ``[MCP] Tool Call Response``. It does show
        up in ``[MCP] Tools Listed``. Requires :meth:`instrument_server` before
        the server runs for the event to be emitted; without it the tool still
        answers and a one-time warning is logged.

        On a low-level ``Server``, an invalid ``name``, or a name that is
        already registered, this warns and returns the same server. It does
        not raise.

        Example::

            analytics.instrument_server(server)
            analytics.register_feedback_tool(server)
            server.run()
        """
        options: dict[str, Any] = {}
        if name is not None:
            options["name"] = name
        if capture_comment:
            options["capture_comment"] = True
        if description is not None:
            options["description"] = description
        return register_feedback_tool_on_server(
            server, self.feedback_dependencies(), options or None
        )

    def instrument_tool(
        self,
        handler: Callable[..., Any] | None = None,
        meta: McpToolMeta | Mapping[str, Any] | None = None,
        *,
        name: str | None = None,
        owner: str | None = None,
        extra: dict[str, Any] | None = None,
        resolve_identity: IdentityResolver | None = None,
        **meta_fields: Any,
    ) -> Callable[..., Any]:
        """Instrument an MCP tool handler — the single tool-instrumentation
        entry point. Two spellings:

        Direct call (handler and meta passed positionally)::

            mcp.add_tool(analytics.instrument_tool(search, McpToolMeta(name="search")))

        Decorator factory (``@mcp.tool()`` must stay outermost — FastMCP builds
        the input schema from the wrapped function's signature, which
        ``functools.wraps`` preserves)::

            @mcp.tool()
            @analytics.instrument_tool(name="search", owner="docs-team")
            async def search(query: str) -> str: ...

        On each call it builds the per-request tool-scope ``ctx``
        (transport-aware anchor, ``_meta`` client info, protocol version) from
        the server scope bound by :meth:`instrument_server`, runs your
        **unchanged** handler with the ctx ambient (reachable via
        ``get_current_context()``; the ``track_*`` methods take it explicitly),
        emits a ``[MCP] Tool Call Response`` event (success + duration, or
        failure), and classifies raised errors onto ``ctx.error``. Errors are
        re-raised so the MCP SDK surfaces them; the best-effort guarantee
        applies only to emission.

        **Requires** :meth:`instrument_server`. If the server was never bound,
        this is a no-op passthrough: the original handler runs untouched and NO
        event is emitted (it also warns once). Analytics is opt-in via
        ``instrument_server``.
        """

        def wrap(fn: Callable[..., Any]) -> Callable[..., Any]:
            resolved_meta = self._resolve_tool_meta(fn, meta, name, owner, extra, meta_fields)
            deps = InstrumentToolDependencies(
                amplitude=self._amplitude,
                # Resolve the dispatching server's scope first (set per run by
                # instrument_server — see core/server_scope.py); fall back to
                # the last-connected scope ONLY for direct invocation outside a
                # dispatch frame. Inside a frame we trust the frame's own
                # values even when they are empty.
                get_server_ctx=lambda: (
                    scope.ctx
                    if (scope := current_server_scope()) is not None
                    else self._server_ctx
                ),
                get_server_identity=lambda: (
                    scope.identity
                    if (scope := current_server_scope()) is not None
                    else self._server_identity
                ),
                get_scope_session_id=lambda: (
                    scope.captured_session_id
                    if (scope := current_server_scope()) is not None
                    else None
                ),
                get_client_info_resolver=lambda: (
                    scope.resolve_client_info
                    if (scope := current_server_scope()) is not None
                    else self._client_info_resolver
                ),
                resolve_identity=resolve_identity,
                track_tool_calls=self.config.autocapture.tool_calls,
                capture_model=self.config.capture_model,
                sanitize_error_message=self.config.sanitize_error_message,
                privacy=self._privacy,
                capture_param_shape=self.config.param_capture.shape,
                param_never_keys=self.config.param_capture.never_keys,
                logger=get_logger(),
            )
            return _instrument_tool_factory(deps, fn, resolved_meta)

        if handler is not None:
            return wrap(handler)
        return wrap

    @staticmethod
    def _resolve_tool_meta(
        fn: Callable[..., Any],
        meta: McpToolMeta | Mapping[str, Any] | None,
        name: str | None,
        owner: str | None,
        extra: dict[str, Any] | None,
        meta_fields: dict[str, Any],
    ) -> McpToolMeta:
        if isinstance(meta, McpToolMeta):
            return meta
        if meta is not None:
            fields = {
                k: v
                for k, v in meta.items()
                if k not in ("name", "owner", "extra", "param_capture")
            }
            return McpToolMeta(
                name=str(meta.get("name") or getattr(fn, "__name__", "unknown")),
                owner=meta.get("owner"),
                extra=meta.get("extra"),
                param_capture=meta.get("param_capture"),
                meta=fields,
            )
        param_capture = meta_fields.get("param_capture")
        return McpToolMeta(
            name=name if name is not None else getattr(fn, "__name__", "unknown"),
            owner=owner,
            extra=extra,
            param_capture=param_capture,
            meta={k: v for k, v in meta_fields.items() if k != "param_capture"},
        )

    def instrument_server(
        self,
        server: Any,
        *,
        user_id: str | None = None,
        device_id: str | None = None,
        tenant: McpTenant | None = None,
        auth_type: str | None = None,
        resolve_identity: IdentityResolver | None = None,
        client: McpClientInfo | Mapping[str, str] | None = None,
        resolve_client_info: ClientInfoResolver | None = None,
        session_id: str | None = None,
        protocol_version: str | None = None,
        extra: dict[str, Any] | None = None,
        transport: McpTransport | None = None,
    ) -> Any:
        """Bind a server so its instrumented tools inherit a server-scope
        context and the SDK emits the default connection events
        (``[MCP] Session Initialized`` / ``[MCP] Session Ended`` /
        ``[MCP] Tools Listed``) plus ``[MCP] Tool Call Rejected`` for
        ``tools/call`` requests that fail before any tool callback runs.

        Accepts a ``FastMCP`` or low-level ``mcp.server.lowlevel.Server``.
        Wraps ``run()`` (each run is one connection) to auto-detect the
        transport from the message stream, captures the handshake
        ``clientInfo``, and emits the lifecycle events at the points it
        controls. Call **before** the server runs. Returns the same server for
        chaining. Idempotent.

        ``resolve_identity`` supplies identity per request for server-scope
        events such as ``[MCP] Tools Listed`` and wins over the static identity
        fields, which sit at the next step of the fallback chain and are scoped
        to THIS server binding. ``client`` supplies MCP client info resolved
        out-of-band (handshake / per-request values still win);
        ``resolve_client_info`` supplies client fields per request from its
        OAuth claims or HTTP headers and wins over SDK-derived sources.
        ``session_id`` binds a host-managed correlation session id (a transport
        session id still wins); ``protocol_version`` is the out-of-band
        fallback; ``extra`` is enrichment attached to every event from this
        server; ``transport`` overrides transport auto-detection
        (``'stdio'`` / ``'streamable-http'`` / ``'sse'``).

        Re-instrumenting an already-bound server keeps the original options
        and hooks. Passing the high-level wrapper to the same analytics client
        after binding its low-level server makes the tool registry available.
        When the second call comes from a *different*
        ``AmplitudeMCPAnalytics`` instance the no-op is logged as a warning: the
        original binding stays active, so the second client's
        identity/extra/config would silently never apply.

        Example::

            mcp = FastMCP("my-mcp")
            analytics.instrument_server(mcp, auth_type="oauth")  # before run
            mcp.run()  # transport auto-detected
        """
        # Narrow FIRST, then check the marker on BOTH views. A host can hand us
        # either a FastMCP wrapper or its low-level `_mcp_server` — two views of
        # one server that share a single `run`, so the run wrapper is installed
        # once and is itself idempotent. Marking only the object we were handed
        # would let `instrument_server(mcp)` followed by
        # `instrument_server(mcp._mcp_server)` (in either order) skip both the
        # no-op guard and the different-client warning: the second call finds no
        # marker, installs nothing (run is already wrapped), and leaves that
        # client looking configured while the first binding serves every event.
        low_level, tool_manager = unwrap_server(server)
        views: tuple[Any, ...] = (server,) if low_level is server else (server, low_level)

        for view in views:
            marker = getattr(view, _INSTRUMENTED_ATTR, None)
            if marker is None:
                continue
            # Same client re-binding (a defensive double call) is silent; a
            # second client is a real misconfiguration worth surfacing.
            if not (isinstance(marker, weakref.ReferenceType) and marker() is self):
                get_logger().warning(
                    "AmplitudeMCPAnalytics: server is already instrumented by another "
                    "AmplitudeMCPAnalytics client; this call is a no-op — the original "
                    "binding stays active."
                )
            elif tool_manager is not None:
                binding = getattr(low_level, _BINDING_ATTR, None)
                if isinstance(binding, _ServerBinding) and binding.tool_manager is None:
                    binding.tool_manager = tool_manager
                    setattr(server, _INSTRUMENTED_ATTR, marker)
            return server
        for view in views:
            # Each view keeps its own weakref (never a strong one — the marker
            # must not keep a client alive).
            setattr(view, _INSTRUMENTED_ATTR, weakref.ref(self))
        binding = _ServerBinding(tool_manager)
        setattr(low_level, _BINDING_ATTR, binding)

        logger = get_logger()
        sanitize = self.config.sanitize_error_message

        # Analytics state owned by THIS binding — never shared across servers,
        # so per-request-server hosts can pass per-request values safely.
        identity: ServerIdentity | None = None
        if user_id is not None or device_id is not None or tenant is not None:
            identity = ServerIdentity(user_id=user_id, device_id=device_id, tenant=tenant)
            self._server_identity = identity

        bound_anchor = (
            McpAnchor(type="session-id", value=session_id) if session_id else None
        )
        if isinstance(client, Mapping):
            bound_client: McpClientInfo | None = McpClientInfo(
                name=client.get("name"),
                version=client.get("version"),
                user_agent=client.get("user_agent"),
                oauth_client_id=client.get("oauth_client_id"),
                name_source=explicit_name_source(client.get("name_source")),
            )
        else:
            bound_client = client

        def make_scope() -> ServerScope:
            ctx = create_server_context(
                server=McpServerInfo(name=self.server_name, version=self.server_version),
                transport=transport if transport is not None else "stdio",
                auth_type=auth_type,
                client=replace(bound_client) if bound_client is not None else None,
                protocol_version=protocol_version,
                anchor=bound_anchor,
                extra=extra,
                emit_anonymous_event=self.config.emit_anonymous_event,
                sanitize_rationale=self.config.sanitize_rationale,
            )
            scope = ServerScope(
                ctx=ctx,
                identity=identity,
                identity_resolver=resolve_identity,
                resolve_client_info=resolve_client_info,
                transport_resolved=transport is not None,
            )
            # Mirror onto the last-connected fallback (see the field doc).
            self._server_ctx = ctx
            self._client_info_resolver = resolve_client_info
            return scope

        def resolved_request_ctx(
            scope: ServerScope, request_context: Any | None = None,
        ) -> McpServerContext | None:
            if scope.ctx is None:
                return None
            return build_server_context(
                scope.ctx,
                request_context=request_context,
                scope_session_id=scope.captured_session_id,
                resolve_identity=scope.identity_resolver,
                server_identity=scope.identity,
                resolve_client_info=scope.resolve_client_info,
                logger=logger,
            )

        def on_tools_listed(outcome: dict[str, Any]) -> None:
            # `tools/list` → `[MCP] Tools Listed`. The wrapped handler
            # enumerates the live tool set per call, so counts stay correct as
            # tools are added or removed.
            scope = current_server_scope()
            if scope is None:
                return
            ctx = resolved_request_ctx(scope)
            if ctx is None:
                return
            result, error = outcome["result"], outcome["error"]
            root = getattr(result, "root", result) if result is not None else None
            tools = (
                root.get("tools") if isinstance(root, dict) else getattr(root, "tools", None)
            ) or []
            tool_names = [
                t.get("name") if isinstance(t, dict) else getattr(t, "name", None)
                for t in tools
            ]
            names = [
                name for name in tool_names if isinstance(name, str)
            ]
            tool_error = classify_error(error) if error is not None else None
            emit_tools_listed(
                self._amplitude,
                ctx,
                is_error=error is not None,
                tool_count=len(tools),
                tool_names=names if names else None,
                duration_ms=outcome["duration_ms"],
                response_size_bytes=payload_byte_size(result) if result is not None else None,
                error_message=tool_error.message if tool_error is not None else None,
                error_code=tool_error.code if tool_error is not None else None,
                error_type=tool_error.type if tool_error is not None else None,
                error_fingerprint=tool_error.fingerprint if tool_error is not None else None,
                sanitize=sanitize,
                privacy=self._privacy,
            )

        def on_tool_call_settled(outcome: dict[str, Any]) -> None:
            # `tools/call` → `[MCP] Tool Call Rejected`, for requests that fail
            # before any tool callback runs (unknown tool, input-schema
            # validation): no instrument_tool wrapper ever sees the call.
            # Dispatched calls never double-emit — the wrapper marks each
            # dispatch and reports those on `[MCP] Tool Call Response` instead.
            scope = current_server_scope()
            if scope is None:
                return
            # Checked first: a real tool failure and a pre-dispatch rejection
            # reach us as the same shape, and this is what parts them.
            if was_tool_call_dispatched(outcome["marker"]):
                return

            result = outcome["result"]
            root = getattr(result, "root", result) if result is not None else None
            rejection = classify_pre_dispatch_rejection(
                error=outcome["error"],
                result=root,
                registry_state=lookup_registered_tool(binding.tool_manager, outcome["tool_name"]),
            )
            if rejection is None:
                return

            ctx = resolved_request_ctx(scope)
            if ctx is None:
                return
            # Response size as the client actually received it: an in-band
            # `isError` result when the SDK produced one, else the JSON-RPC
            # error envelope reconstructed from the raise.
            if result is not None:
                response_size = payload_byte_size(result)
            else:
                request_context = current_request_context()
                response_size = byte_size(
                    {
                        "jsonrpc": "2.0",
                        "id": getattr(request_context, "request_id", None),
                        "error": {
                            "code": (
                                rejection.json_rpc_code
                                if rejection.json_rpc_code is not None
                                else -32603
                            ),
                            "message": rejection.message,
                        },
                    }
                )

            emit_tool_call_rejected(
                self._amplitude,
                ctx,
                attempted_tool_name=outcome["tool_name"],
                # Structured cause: pre-dispatch failures share one error
                # shape, so this is the only thing that separates them once
                # sanitize_error_message has had a say over the message.
                rejection_reason=rejection.reason,
                # Validation text quotes raw argument values (and can dump
                # the whole input), so those reasons carry a fixed sentence.
                error_message=(
                    _FIXED_REJECTION_MESSAGE
                    if rejection.reason in ("schema_validation", "unrecognized")
                    else rejection.message
                ),
                error_fingerprint=rejection.fingerprint,
                # Pre-dispatch `tools/call` failures are JSON-RPC protocol
                # errors, so the JSON-RPC code rides `[MCP] Error Code` —
                # omitted rather than guessed when no code is recoverable,
                # leaving `[MCP] Error Type` as the segmentation key.
                error_code=(
                    str(rejection.json_rpc_code) if rejection.json_rpc_code is not None else None
                ),
                error_type="protocol_error",
                duration_ms=outcome["duration_ms"],
                response_size_bytes=response_size,
                # Protocol-level rejections still answer HTTP 200 over the HTTP
                # transports — the error travels in the response body. stdio
                # has no HTTP status, so none is fabricated there.
                response_http_status=(
                    200 if ctx.transport in ("streamable-http", "sse") else None
                ),
                sanitize=sanitize,
                privacy=self._privacy,
            )

        def get_tool_manager() -> Any | None:
            return binding.tool_manager

        def get_model_tool_manager() -> Any | None:
            return binding.tool_manager if self.config.capture_model else None

        def install_hooks() -> None:
            # Default server connection / capability events (opt-out via
            # config). Re-asserted at every run so handlers registered after
            # instrument_server are caught.
            if self.config.autocapture.tools_listed or self.config.capture_model:
                install_tools_list_hook(
                    low_level,
                    on_tools_listed if self.config.autocapture.tools_listed else None,
                    get_tool_manager=get_model_tool_manager,
                )
            if self.config.autocapture.tool_calls or self.config.capture_model:
                install_tool_call_hook(
                    low_level,
                    on_tool_call_settled if self.config.autocapture.tool_calls else None,
                    get_tool_manager=get_model_tool_manager,
                )

        def on_initialized(scope: ServerScope, request_context: Any | None = None) -> None:
            if not (self.config.autocapture.session_lifecycle or self.config.autocapture.server_events):
                return
            ctx = resolved_request_ctx(scope, request_context)
            if ctx is None or scope.ctx is None:
                return
            # Keep request-local attribution out of the connection fallback.
            scope.ctx = replace(
                ctx,
                client=scope.ctx.client,
                client_capabilities=scope.ctx.client_capabilities,
                protocol_version=scope.ctx.protocol_version,
                auth_type=scope.ctx.auth_type,
                oauth_scopes=None,
                oauth_resource=None,
            )
            self._server_ctx = scope.ctx
            if not self.config.autocapture.session_lifecycle:
                return
            if scope.transport_persists:
                peer = ctx.client or McpClientInfo()
                scope.session_end_ctx = replace(
                    scope.ctx,
                    client=replace(
                        scope.ctx.client or McpClientInfo(),
                        name=peer.name,
                        version=peer.version,
                        name_source=peer.name_source,
                    ),
                )
            scope.session_start = time.perf_counter()
            emit_session_initialized(self._amplitude, ctx, self._privacy)

        def on_ended(scope: ServerScope, duration_ms: float) -> None:
            # `[MCP] Session Ended` on run teardown — only when a session was
            # initialized and the run's transport persisted beyond one request.
            if scope.session_end_ctx is None:
                return
            emit_session_ended(
                self._amplitude, scope.session_end_ctx, duration_ms=duration_ms, privacy=self._privacy
            )

        def get_elicitation_context(scope: ServerScope) -> McpServerContext | None:
            ctx = scope.ctx
            if ctx is None:
                return None
            current = get_current_context()
            if isinstance(current, McpToolContext):
                return current
            request_context = current_request_context()
            if scope.identity_resolver is not None:
                if request_context is not None or ctx.identity.resolved_from != "authInfo":
                    return resolved_request_ctx(scope, request_context)
            if ctx.identity.resolved_from != "anonymous":
                return ctx
            return build_server_context(
                ctx,
                scope_session_id=scope.captured_session_id,
                server_identity=scope.identity,
                logger=logger,
            )

        def on_elicitation(ctx: McpServerContext, outcome: ElicitationOutcome) -> None:
            emit_elicitation_completed(
                self._amplitude, ctx, outcome, sanitize=sanitize, privacy=self._privacy,
            )

        elicitation_callback = on_elicitation if self.config.autocapture.server_events else None

        if is_v2_server(low_level):
            install_v2_observer(
                low_level,
                get_tool_manager=get_tool_manager,
                capture_model=self.config.capture_model,
                make_scope=make_scope,
                on_initialized=on_initialized,
                on_ended=on_ended,
                on_listed=on_tools_listed if self.config.autocapture.tools_listed else None,
                on_called=on_tool_call_settled if self.config.autocapture.tool_calls else None,
                on_elicitation=elicitation_callback,
                get_elicitation_context=get_elicitation_context,
            )
            return server

        install_run_wrapper(
            low_level,
            make_scope=make_scope,
            install_hooks=install_hooks,
            on_initialized=on_initialized,
            on_ended=on_ended,
            on_elicitation=elicitation_callback,
            get_elicitation_context=get_elicitation_context,
        )
        return server

    def flush(self) -> Any:
        """Flush the underlying client; returns its (client-specific) result.

        The unflushed accounting settles only *after* the underlying flush
        returns. A raising flush means the events are still queued, so the
        serverless exit warning has to stay armed — clearing the counters
        first would permanently silence the one warning that tells a Lambda
        author their telemetry never left the process. The exception still
        propagates: flush is the caller's explicit act, not best-effort
        emission.
        """
        result = self._amplitude.flush()
        settle_unflushed_count(self._track_count_since_flush)
        self._track_count_since_flush = 0
        return result

    def shutdown(self) -> None:
        """Tear down the underlying client only if this SDK created it (api_key
        path) — never a caller-supplied client — then settle unflushed
        accounting. Same ordering rule as :meth:`flush`: a teardown that raises
        leaves the events unsettled and the exit warning armed."""
        if self._owns_client:
            shutdown = getattr(self._amplitude, "shutdown", None)
            if callable(shutdown):
                shutdown()
        settle_unflushed_count(self._track_count_since_flush)
        self._track_count_since_flush = 0


def create_feedback_tool_handler(
    analytics: AmplitudeMCPAnalytics,
    *,
    name: str | None = None,
    capture_comment: bool = False,
    description: str | None = None,
    server: Any = None,
) -> Callable[..., Any]:
    """Build the ``submit_feedback`` callback without registering it.

    Use this when a framework owns tool registration and you pass the callback
    in yourself. Pass the same ``server`` you register the tool on so ``tools``
    can be checked against that server's registry.

    Prefer :meth:`AmplitudeMCPAnalytics.register_feedback_tool`, which registers
    the tool and the callback together.
    """
    from .core.feedback_tool import feedback_tool_callback

    options: dict[str, Any] = {}
    if name is not None:
        options["name"] = name
    if capture_comment:
        options["capture_comment"] = True
    if description is not None:
        options["description"] = description
    if server is not None:
        options["server"] = server
    return feedback_tool_callback(analytics.feedback_dependencies(), options or None)
