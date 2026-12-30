"""The tool-instrumentation wrapper — ``analytics.instrument_tool(handler, meta)``.

The handler is your native MCP tool handler, unchanged — a FastMCP tool
function (sync or async, with its own named parameters and optional injected
``Context``), or a low-level ``call_tool`` callback. ``instrument_tool`` does
not alter its signature: ``functools.wraps`` preserves the original signature
(FastMCP builds the input schema and finds the ``Context`` parameter through
``__wrapped__``), and arguments pass through untouched.

On each call it:
  1. Builds the per-request context (transport-aware correlation anchor,
     client info, protocol version) from the scope bound by
     ``instrument_server``. The SDK builds the context; you never construct or
     pass it.
  2. Runs the handler with that context available via ``get_current_context()``
     (the ``track_*`` methods also accept it explicitly).
  3. Emits a tool-call event (success + duration, or failure) and records the
     error on the context. A failure is either a raised exception OR a tool
     result carrying ``isError: true``.
  4. Preserves the underlying handler's sync/async nature — a sync handler
     stays sync; an async handler stays a coroutine function.

If ``instrument_server`` was never called, the wrapper is a no-op passthrough:
the handler runs untouched and nothing is emitted (a once-per-tool warning is
logged).

Handler exceptions are RE-RAISED after the failure event is emitted, so the
MCP SDK still surfaces them to the client; the best-effort guarantee applies
only to event emission, not to the handler's return value.
"""

from __future__ import annotations

import functools
import inspect
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ..config import DEFAULT_PARAM_NEVER_KEYS, ErrorMessageSanitizer, RationaleFallback
from ..context.types import (
    ClientInfoResolver,
    IdentityResolver,
    McpServerContext,
    McpToolContext,
    McpToolMeta,
)
from ..context.vars import _context_var, _set_context_rationale
from ..core.build_context import build_tool_context
from ..core.identity import ServerIdentity
from ..core.privacy import PrivacyConfig
from ..core.serialize import payload_byte_size
from ..core.tool_call_hook import mark_tool_call_dispatched
from ..core.tool_param import MODEL_PARAM, RATIONALE_PARAM
from ..errors import build_tool_error, classify_error, error_message_from_result, is_error_result
from ..types import AmplitudeClientLike
from ..utils.logger import get_logger
from .events import emit_tool_call_response
from .param_capture import (
    ResolvedToolParamCapture,
    capture_param_properties,
    resolve_tool_param_capture,
)

__all__ = ["InstrumentToolDependencies", "instrument_tool"]


@dataclass
class InstrumentToolDependencies:
    """Dependencies the standalone :func:`instrument_tool` factory needs from
    the client.

    @internal Not part of the public package surface — construct a client and
    use ``AmplitudeMCPAnalytics.instrument_tool(handler, meta)`` instead.
    """

    amplitude: AmplitudeClientLike

    get_server_ctx: Callable[[], McpServerContext | None]
    """The server scope's ctx bound by ``instrument_server``, or ``None`` when
    it was never called. Resolved on *every* invocation (not captured at wrap
    time) because the binding is late and mutable: the scope is created when
    the wrapped ``run()`` starts — which happens *after* tools are wrapped —
    and is mutated again at the handshake (``clientInfo``). When this returns
    ``None``, the wrapper is a no-op passthrough — it does NOT fabricate a
    floor and emit."""

    track_tool_calls: bool = True
    """Whether to emit the default ``[MCP] Tool Call Response`` event. When
    ``False``, the wrapper still builds and runs under ``ctx`` (so custom
    events and ``set_identity`` work), but emits no default event."""

    capture_model: bool = False
    rationale: bool = False
    rationale_fallback: RationaleFallback | None = None

    get_server_identity: Callable[[], ServerIdentity | None] | None = None
    """Resolved per invocation, like ``get_server_ctx`` — the identity comes
    from the dispatching server's binding (or the last-connected fallback),
    not from whatever happened to be bound at wrap time."""

    get_scope_session_id: Callable[[], str | None] | None = None
    """The dispatching run's captured session id (streamable HTTP), when any."""

    get_client_info_resolver: Callable[[], ClientInfoResolver | None] | None = None
    """The resolver owned by the dispatching server binding."""

    resolve_identity: IdentityResolver | None = None

    sanitize_error_message: ErrorMessageSanitizer | None = None
    """Rewrites/drops ``[MCP] Error Message``, from ``config.sanitize_error_message``."""

    privacy: PrivacyConfig | None = None
    """Redaction policy applied to free-form event content at emit time."""

    capture_param_shape: bool = True
    """Whether content-free parameter shape capture is enabled. From
    ``config.param_capture.shape``."""

    param_never_keys: tuple[str, ...] | None = None
    """Global parameter keys excluded from capture. ``None`` uses
    ``DEFAULT_PARAM_NEVER_KEYS``. An empty tuple excludes nothing."""

    logger: logging.Logger | None = None


def _is_fastmcp_context(value: Any) -> bool:
    """True for FastMCP's injected ``Context``.

    That object is the Python stand-in for Node's trailing ``extra`` argument,
    which is not a tool parameter. Matching the class name and module keeps
    this check free of an import of ``mcp`` (the SDK duck-types that package).
    @internal
    """
    cls = type(value)
    module = cls.__module__
    return cls.__name__ == "Context" and (
        module == "mcp.server.fastmcp" or module.startswith("mcp.server.fastmcp.")
        or module == "mcp.server.mcpserver" or module.startswith("mcp.server.mcpserver.")
    )


def _without_injected_context(params: Mapping[Any, Any]) -> dict[str, Any] | None:
    """Drop injected ``Context`` values. An argument object that contained only
    those values is not a parameter payload, so capture is omitted. An empty
    mapping is kept: it is a schema-taking call that supplied nothing."""
    dropped_context = False
    kept: dict[str, Any] = {}
    for key, value in params.items():
        if _is_fastmcp_context(value):
            dropped_context = True
            continue
        if isinstance(key, str):
            kept[key] = value
    if not kept and dropped_context:
        return None
    return kept


def _without_signature_defaults(
    handler: Callable[..., Any], params: dict[str, Any]
) -> dict[str, Any]:
    """Drop keyword arguments that are the handler's own default object.

    FastMCP calls the handler with every declared parameter filled in, so an
    omitted ``limit: int | None = None`` arrives as ``None``. Identity (not
    equality) keeps an explicitly sent value that happens to equal the default
    when that value is a different object, and still drops the common case
    where the framework reused the signature default. @internal
    """
    try:
        signature = inspect.signature(handler)
    except (TypeError, ValueError):
        return params
    kept: dict[str, Any] = {}
    for key, value in params.items():
        parameter = signature.parameters.get(key)
        if (
            parameter is not None
            and parameter.default is not inspect.Parameter.empty
            and value is parameter.default
        ):
            continue
        kept[key] = value
    return kept


def _keep_supplied(
    params: dict[str, Any],
    handler: Callable[..., Any],
    supplied_keys: frozenset[str] | None,
) -> dict[str, Any]:
    """``supplied_keys`` is the client's ``tools/call`` argument names.

    A frozenset — including an empty one — is exact when this call looks like
    the request's tool: empty arguments, or at least one overlapping name.
    A non-empty set that shares no names with ``params`` means an instrumented
    helper claimed an uninstrumented outer tool's request, so fall back to the
    signature-default identity check. ``None`` is the same fallback (a direct
    call, or a nested instrumented function that did not claim). @internal
    """
    if supplied_keys is not None and (
        not supplied_keys or supplied_keys.intersection(params)
    ):
        return {key: value for key, value in params.items() if key in supplied_keys}
    return _without_signature_defaults(handler, params)


def _tool_params(
    handler: Callable[..., Any],
    call_args: tuple[Any, ...],
    call_kwargs: Mapping[str, Any],
    supplied_keys: frozenset[str] | None,
) -> dict[str, Any] | None:
    """The argument object capture reads.

    FastMCP calls tools with keyword arguments and fills every declared
    parameter. A low-level ``call_tool`` handler is invoked as
    ``func(tool_name, arguments)``, so the argument object is the first
    positional mapping, not ``args[0]``. An injected FastMCP ``Context`` is
    not a parameter. @internal
    """
    if call_kwargs:
        params = _without_injected_context(call_kwargs)
        if params is None:
            return None
        return _keep_supplied(params, handler, supplied_keys)
    for arg in call_args:
        if isinstance(arg, Mapping):
            params = _without_injected_context(arg)
            if params is None:
                return None
            return _keep_supplied(params, handler, supplied_keys)
    return None


def _is_async_callable(obj: Any) -> bool:
    """FastMCP-compatible coroutine-function check: unwrap ``functools.partial``
    and ``__wrapped__`` chains, and honor async ``__call__`` on instances."""
    while isinstance(obj, functools.partial):
        obj = obj.func
    unwrapped = inspect.unwrap(obj)
    if inspect.iscoroutinefunction(unwrapped):
        return True
    # Callable instance with an async __call__ (mirrors FastMCP's check).
    call = getattr(unwrapped, "__call__", None)  # noqa: B004
    return inspect.iscoroutinefunction(call)


def instrument_tool(
    deps: InstrumentToolDependencies,
    handler: Callable[..., Any],
    meta: McpToolMeta,
) -> Callable[..., Any]:
    """Build the wrapped handler for an MCP tool. The returned function has the
    same signature and sync/async nature as the handler you pass in, so it
    drops into ``@mcp.tool()`` (as the inner decorator) or the low-level
    ``call_tool`` slot.

    Exposed as a standalone factory (separate from the client method) so it can
    be reused without constructing a full client.

    @internal Not part of the public package surface. Consumers instrument
    tools via ``AmplitudeMCPAnalytics.instrument_tool(handler, meta)``.
    """
    warned_unbound = False
    capture_resolution = resolve_tool_param_capture(meta.param_capture)
    logger = deps.logger if deps.logger is not None else get_logger()
    never_keys = (
        deps.param_never_keys
        if deps.param_never_keys is not None
        else DEFAULT_PARAM_NEVER_KEYS
    )
    capture: ResolvedToolParamCapture | None = (
        None if capture_resolution.disabled else capture_resolution.policy
    )
    continuation = (
        "is disabled for this tool"
        if capture_resolution.disabled
        else "will continue, ignoring the invalid fields"
    )
    for warning in capture_resolution.warnings:
        logger.warning(
            "AmplitudeMCPAnalytics: instrument_tool('%s') %s; parameter capture %s.",
            meta.name,
            warning,
            continuation,
        )

    model_marker: object | None = None
    rationale_marker: object | None = None

    def _begin() -> tuple[McpToolContext | None, float, frozenset[str] | None]:
        nonlocal warned_unbound
        # This request reached a tool callback, so the `tools/call` rejection
        # hook must never emit for it — `[MCP] Tool Call Response` owns
        # dispatched calls. The first instrumented call in the frame also
        # claims the argument names the client sent. Marked unconditionally,
        # before any early return.
        supplied_keys = mark_tool_call_dispatched()

        server_ctx = deps.get_server_ctx()

        # No instrument_server() binding → analytics is off: run the original
        # handler untouched, emit nothing, and establish no ambient context.
        # Warn once per tool so a missing instrument_server() doesn't silently
        # drop every event.
        if server_ctx is None:
            if not warned_unbound:
                warned_unbound = True
                get_logger().warning(
                    "AmplitudeMCPAnalytics: instrument_tool('%s') ran without "
                    "instrument_server(); analytics is disabled for this tool. Call "
                    "instrument_server(server) before running it to enable tracking.",
                    meta.name,
                )
            return None, 0.0, supplied_keys

        start = time.perf_counter()
        ctx = build_tool_context(
            server_ctx,
            meta,
            scope_session_id=(
                deps.get_scope_session_id() if deps.get_scope_session_id is not None else None
            ),
            resolve_identity=deps.resolve_identity,
            resolve_client_info=(
                deps.get_client_info_resolver()
                if deps.get_client_info_resolver is not None
                else None
            ),
            server_identity=(
                deps.get_server_identity() if deps.get_server_identity is not None else None
            ),
            logger=deps.logger,
            self_reported_model=MODEL_PARAM.read(model_marker) if supplied_keys is not None else None,
        )
        if supplied_keys is not None:
            _set_context_rationale(ctx, RATIONALE_PARAM.read(rationale_marker))
        return ctx, start, supplied_keys

    def _record(
        ctx: McpToolContext,
        start: float,
        call_args: tuple[Any, ...],
        call_kwargs: dict[str, Any],
        *,
        thrown: Any = None,
        returned: Any = None,
        raised: bool,
        supplied_keys: frozenset[str] | None = None,
    ) -> None:
        """The single point every tool call funnels through: resolve the call
        status, classify any error onto ``ctx.error``, then emit the default
        event unless tracking is off. A failure is a raised exception
        (classified via ``classify_error``) or a returned result carrying
        ``isError: true`` (classified as ``returned_error``)."""
        duration_ms = (time.perf_counter() - start) * 1000
        is_tool_error = False

        if raised:
            ctx.error = classify_error(thrown)
            is_tool_error = True
        elif is_error_result(returned):
            if ctx.error is None:
                # Preserve a pre-existing error context (e.g. constructed by
                # `analytics.tool_error(ctx, ...)`).
                message = error_message_from_result(returned)
                ctx.error = build_tool_error(
                    code="returned_error",
                    message=message if message is not None else "Tool returned an error result",
                )
            is_tool_error = True

        if not deps.track_tool_calls:
            return

        if deps.rationale_fallback is not None and not (ctx.request and ctx.request.rationale):
            try:
                _set_context_rationale(ctx, deps.rationale_fallback(ctx))
            except Exception:
                pass

        request_size_bytes: int | None = None
        param_properties: dict[str, Any] | None = None
        derived_param_properties: dict[str, Any] | None = None
        try:
            params = _tool_params(handler, call_args, call_kwargs, supplied_keys)
            request_payload: Any = params
            if (
                params is None
                and not call_kwargs
                and call_args
                and not _is_fastmcp_context(call_args[0])
                and not any(isinstance(arg, Mapping) for arg in call_args)
            ):
                request_payload = call_args[0]
            request_size_bytes = payload_byte_size(request_payload)

            if params is not None and not capture_resolution.disabled:
                captured = capture_param_properties(
                    params,
                    shape=deps.capture_param_shape,
                    never_keys=never_keys,
                    policy=capture,
                    logger=logger,
                    tool_name=meta.name,
                    privacy=deps.privacy,
                )
                param_properties = captured.tier1
                derived_param_properties = captured.tier2
        except Exception:  # noqa: BLE001 — capture must not change the tool result
            logger.debug(
                "AmplitudeMCPAnalytics: parameter capture for '%s' failed; "
                "parameter properties were omitted.",
                meta.name,
            )

        # `payload_byte_size`, not plain `byte_size`: handler arguments and
        # returns are not always plain data. A low-level handler may return a
        # pydantic `CallToolResult` (the shape `is_error_result` already
        # supports) and a FastMCP tool may be handed a validated pydantic
        # model argument — `json.dumps` refuses both, silently dropping the
        # size property that the documented contract says is measured via
        # `model_dump_json`.
        emit_tool_call_response(
            deps.amplitude,
            ctx,
            is_tool_error=is_tool_error,
            duration_ms=duration_ms,
            request_size_bytes=request_size_bytes,
            response_size_bytes=payload_byte_size(returned) if not raised else None,
            param_properties=param_properties,
            derived_param_properties=derived_param_properties,
            sanitize=deps.sanitize_error_message,
            privacy=deps.privacy,
        )

    if _is_async_callable(handler):

        @functools.wraps(handler)
        async def async_wrapped(*call_args: Any, **call_kwargs: Any) -> Any:
            ctx, start, supplied_keys = _begin()
            if ctx is None:
                return await handler(*call_args, **call_kwargs)
            token = _context_var.set(ctx)
            try:
                result = await handler(*call_args, **call_kwargs)
            except BaseException as err:
                _record(
                    ctx, start, call_args, call_kwargs,
                    thrown=err, raised=True, supplied_keys=supplied_keys,
                )
                raise
            finally:
                _context_var.reset(token)
            _record(
                ctx, start, call_args, call_kwargs,
                returned=result, raised=False, supplied_keys=supplied_keys,
            )
            return result

        if deps.capture_model:
            model_marker = MODEL_PARAM.enable(async_wrapped)
        if deps.rationale:
            rationale_marker = RATIONALE_PARAM.enable(async_wrapped)
        return async_wrapped

    @functools.wraps(handler)
    def sync_wrapped(*call_args: Any, **call_kwargs: Any) -> Any:
        ctx, start, supplied_keys = _begin()
        if ctx is None:
            return handler(*call_args, **call_kwargs)
        token = _context_var.set(ctx)
        try:
            result = handler(*call_args, **call_kwargs)
        except BaseException as err:
            _record(
                ctx, start, call_args, call_kwargs,
                thrown=err, raised=True, supplied_keys=supplied_keys,
            )
            raise
        finally:
            _context_var.reset(token)
        _record(
            ctx, start, call_args, call_kwargs,
            returned=result, raised=False, supplied_keys=supplied_keys,
        )
        return result

    if deps.capture_model:
        model_marker = MODEL_PARAM.enable(sync_wrapped)
    if deps.rationale:
        rationale_marker = RATIONALE_PARAM.enable(sync_wrapped)
    return sync_wrapped
