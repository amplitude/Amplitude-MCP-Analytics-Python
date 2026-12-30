"""Build a request-resolved ``ctx`` from a live MCP request (internal). Reads
the SDK's per-request ``RequestContext`` and composes the pure context
factories. In ``core/`` (not the SDK-free public ``context/``) because it is
SDK-aware and not public.

Per-request facts — request id, ``_meta``, session, and, on HTTP transports,
the ASGI request with headers — are read from the SDK's ambient
``request_ctx`` ContextVar, the same seam the SDK populates once per request,
rather than requiring the raw request object to be passed in explicitly.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import threading
import uuid
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from ..context.client_attribution import (
    client_field,
    client_name_source,
    client_string,
    read_client_identity,
    select_client_identity,
)
from ..context.factory import create_server_context, create_tool_context
from ..context.types import (
    ClientInfoResolver,
    IdentityResolver,
    McpAnchor,
    McpClientInfo,
    McpCorrelation,
    McpRequestInfo,
    McpServerContext,
    McpToolContext,
    McpToolMeta,
    ResolveClientInfoInput,
)
from .client_capabilities import read_client_capabilities
from .identity import ServerIdentity, resolve_identity_from_chain
from .mcp import (
    current_request_context,
    read_request_header,
    request_auth_info,
    request_auth_scheme,
    request_client_capabilities,
    request_client_info,
    request_envelope_value,
    request_headers,
    request_meta_value,
    request_protocol_version,
)

__all__ = ["build_server_context", "build_tool_context", "resolve_transport_evidence"]

# The complete W3C `traceparent` shape: `version-traceid-parentid-flags`, all
# hex, exactly four fields. Anything looser (extra trailing fields, a truncated
# parent id) is a malformed header, not a correlation key — see _parse_trace_id.
# Case-insensitive by tolerance: the spec mandates lowercase, but a
# case-correct-otherwise header is far more likely a sloppy producer than an
# unrelated value, and the parsed id is lowercased for cross-SDK parity.
_TRACEPARENT_RE = re.compile(
    r"^(?P<version>[0-9a-f]{2})"
    r"-(?P<trace_id>[0-9a-f]{32})"
    r"-(?P<parent_id>[0-9a-f]{16})"
    r"-(?P<flags>[0-9a-f]{2})$",
    re.IGNORECASE,
)


_process_anchor_lock = threading.Lock()
_process_anchor: tuple[int, str] | None = None

_META_CLIENT_INFO = "io.modelcontextprotocol/clientInfo"
_META_CLIENT_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
_META_AI_INVOCATION = "io.modelcontextprotocol/aiInvocation"
_META_CODEX_TURN_METADATA = "x-codex-turn-metadata"
_META_PROTOCOL_VERSION = "io.modelcontextprotocol/protocolVersion"


def _process_anchor_value() -> str:
    """The stdio anchor value for this process: the pid plus a per-process
    random token, minted once and reused for the process lifetime.

    The pid **alone** is not a safe anchor value. It is a small integer
    recycled per machine, so two unrelated servers on two different hosts that
    happened to draw the same pid produced the same anchor key — and the anchor
    key is used verbatim as ``user_id`` (``process:<pid>``) as well as hashed
    into ``device_id``. Distinct installations silently merged into one
    Amplitude user. The random suffix makes the value globally unique while
    keeping the pid readable in logs.

    Re-minted when the pid changes so a forked child does not inherit its
    parent's identity. @internal
    """
    global _process_anchor
    pid = os.getpid()
    cached = _process_anchor
    if cached is not None and cached[0] == pid:
        return cached[1]
    with _process_anchor_lock:
        # Re-check under the lock: without it two threads racing on first use
        # would mint two tokens, splitting one process across two devices.
        cached = _process_anchor
        if cached is not None and cached[0] == pid:
            return cached[1]
        value = f"{pid}-{uuid.uuid4().hex}"
        _process_anchor = (pid, value)
        return value


def resolve_transport_evidence(request: Any) -> str | None:
    """Classify the transport from a message's HTTP request object (when the
    transport attached one via ``ServerMessageMetadata.request_context``).

    - No request / no headers → no evidence (stdio stays the default).
    - ``session_id`` query param → ``sse`` (the deprecated HTTP+SSE transport).
    - Otherwise → ``streamable-http`` (with or without an ``mcp-session-id``
      header — stateless streamable HTTP carries none).

    @internal
    """
    if request is None:
        return None
    headers = getattr(request, "headers", None)
    if headers is None:
        return None
    query_params = getattr(request, "query_params", None)
    if query_params is not None:
        try:
            if query_params.get("session_id"):
                return "sse"
        except Exception:
            pass
    return "streamable-http"


def _parse_trace_id(traceparent: Any) -> str | None:
    """Parse the trace-id (2nd field, 32 hex chars) from a W3C ``traceparent``:
    ``version-traceid-parentid-flags``. ``None`` if absent or malformed.

    The **whole** header must be well formed before its trace id becomes a
    correlation anchor — validating only the trace-id field would let
    ``00-<trace-id>-0000000000000000-01-junk`` (or any other malformed value
    that happens to carry 32 hex in the second position) stitch unrelated
    requests together under one identity. Rejected: anything but exactly four
    hyphen-separated fields (a future spec version that appends fields would
    have to be allowed for here deliberately), a non-hex or wrong-length
    field, the ``ff`` version (forbidden by the spec), and the all-zero
    trace-id or parent-id sentinels ("invalid" per W3C).

    A **valid** header still yields the identical lowercase 32-hex trace id,
    so cross-SDK trace correlation is unaffected by which side parses it.
    @internal
    """
    if not isinstance(traceparent, str):
        return None
    match = _TRACEPARENT_RE.match(traceparent.strip())
    if match is None:
        return None
    # `ff` is explicitly forbidden; any other version number is accepted so a
    # future revision still correlates (only its four-field form — a version
    # that appends fields would need a deliberate revisit here).
    if match.group("version").lower() == "ff":
        return None
    trace_id = match.group("trace_id").lower()
    if trace_id == "0" * 32 or match.group("parent_id") == "0" * 16:
        return None
    return trace_id


def _request_session_id(request_context: Any | None, scope_session_id: str | None) -> str | None:
    """The session id for this request: the ``mcp-session-id`` header
    (stateful streamable HTTP), the ``session_id`` query param (sse), else the
    scope-captured id (the streamable-http initialize POST carries no header —
    the server mints the id in its response)."""
    header = read_request_header(request_context, "mcp-session-id")
    if header is not None:
        return header
    request = getattr(request_context, "request", None) if request_context is not None else None
    query_params = getattr(request, "query_params", None)
    if query_params is not None:
        try:
            value = query_params.get("session_id")
            if isinstance(value, str) and value != "":
                return value
        except Exception:
            pass
    return scope_session_id


def _request_traceparent(request_context: Any | None) -> Any:
    """The W3C ``traceparent`` candidate for this request: the standard HTTP
    header first, MCP ``_meta`` as the fallback.

    The header is the transport-level truth for this hop — it is what every
    W3C-compliant client, proxy, and tracing SDK propagates automatically,
    while ``_meta.traceparent`` is an in-band convention an MCP client has to
    opt into. Reading only ``_meta`` loses correlation for normally-instrumented
    stateless HTTP callers, and a lost anchor means a fresh anonymous floor —
    i.e. a dropped event by default.

    A header that fails :func:`_parse_trace_id` yields to ``_meta`` rather than
    poisoning the request: a malformed header is not evidence that the ``_meta``
    value is stale. stdio has no HTTP request, so this reduces to ``_meta``
    there. @internal
    """
    header = read_request_header(request_context, "traceparent")
    if _parse_trace_id(header) is not None:
        return header
    return request_meta_value(request_context, "traceparent")


def _resolve_correlation(traceparent: object) -> McpCorrelation:
    return McpCorrelation(trace_id=_parse_trace_id(traceparent))


def _resolve_anchor(
    transport: str,
    session_id: str | None,
    bound_anchor: McpAnchor | None,
    traceparent: Any,
) -> McpAnchor:
    """Per-request correlation anchor, by transport:

    - **stdio** → process lifetime.
    - **HTTP with a session id** (stateful streamable HTTP / sse) → the session id.
    - **HTTP, host-managed sessions** — a session-id anchor bound via
      ``instrument_server(session_id=...)`` when the transport carries none.
    - **HTTP, stateless** (no session id anywhere) → W3C trace context if
      propagated (``traceparent`` header, else ``_meta`` — see
      :func:`_request_traceparent`), else an anonymous per-request floor
      (aggregate-only).

    A session id is never assumed — its absence selects the stateless branch.
    @internal
    """
    if transport == "stdio":
        return McpAnchor(type="process", value=_process_anchor_value())

    if session_id:
        return McpAnchor(type="session-id", value=session_id)

    # Host-managed session bound on the server scope (per-request servers whose
    # session ids live in the host's own store, not on the transport).
    if bound_anchor is not None and bound_anchor.type == "session-id" and bound_anchor.value:
        return bound_anchor

    trace_id = _parse_trace_id(traceparent)
    if trace_id is not None:
        return McpAnchor(type="trace", value=trace_id)

    # Anonymous per-request floor.
    return McpAnchor(type="anonymous", value=str(uuid.uuid4()))


def _resolve_client_info(
    request_context: Any | None,
    server_ctx: McpServerContext,
    *,
    auth_info: dict[str, Any] | None = None,
    resolve_client_info: ClientInfoResolver | None = None,
    logger: logging.Logger | None = None,
) -> McpClientInfo:
    """Resolve per-request client info using the shared cross-SDK precedence."""
    from_host: McpClientInfo | Mapping[str, str | None] | None = None
    if resolve_client_info is not None:
        try:
            from_host = resolve_client_info(
                ResolveClientInfoInput(
                    auth_info=auth_info,
                    headers=request_headers(request_context),
                )
            )
        except Exception as error:
            if logger is not None:
                logger.warning(
                    "resolve_client_info callback threw: %s — falling back to "
                    "the SDK's own client resolution.",
                    error,
                )

    def host_value(name: str) -> str | None:
        return client_string(client_field(from_host, name))

    connection_client = server_ctx.client
    identity = select_client_identity(
        read_client_identity(from_host, "oauth" if host_value("name_source") == "oauth" else "host"),
        read_client_identity(
            request_meta_value(request_context, _META_CLIENT_INFO), "request-metadata"
        ),
        read_client_identity(request_meta_value(request_context, "clientInfo"), "request-metadata"),
        read_client_identity(request_client_info(request_context), "handshake"),
        read_client_identity(connection_client, client_name_source(connection_client)),
    )
    user_agent = (
        host_value("user_agent")
        or client_string(read_request_header(request_context, "user-agent"))
        or client_string(client_field(connection_client, "user_agent"))
    )
    client_id = auth_info.get("client_id") if auth_info is not None else None
    return McpClientInfo(
        name=identity.name,
        version=identity.version,
        name_source=identity.name_source,
        user_agent=user_agent,
        oauth_client_id=host_value("oauth_client_id") or client_string(client_id),
    )


def _resolve_client_capabilities(
    request_context: Any | None, inherited: list[str] | None,
) -> list[str] | None:
    for key in (_META_CLIENT_CAPABILITIES, "clientCapabilities"):
        for read in (request_envelope_value, request_meta_value):
            capabilities = read_client_capabilities(read(request_context, key))
            if capabilities is not None:
                return capabilities or None
    return inherited or request_client_capabilities(request_context) or None


def _resolve_protocol_version(request_context: Any | None) -> str | None:
    """Protocol version from the request or the upstream request context. @internal"""
    return (
        client_string(read_request_header(request_context, "mcp-protocol-version"))
        or client_string(request_meta_value(request_context, _META_PROTOCOL_VERSION))
        or client_string(request_meta_value(request_context, "protocolVersion"))
        or request_protocol_version(request_context)
    )


def _resolve_auth_type(request_context: Any, auth_info: dict[str, Any] | None) -> str | None:
    if auth_info is not None:
        return (
            "oauth" if any(auth_info.get(key) is not None for key in ("client_id", "scopes", "resource"))
            else "bearer"
        )
    return request_auth_scheme(request_context)


def _resolve_oauth_scopes(value: Any) -> list[str] | None:
    scopes = value.split() if isinstance(value, str) else value
    if not isinstance(scopes, list):
        return None
    return sorted(
        {scope.strip() for scope in scopes if isinstance(scope, str) and scope.strip()},
        key=lambda scope: scope.encode("utf-16-be", errors="surrogatepass"),
    ) or None


def _normalize_url_path(path: str) -> str:
    segments: list[str] = []
    parts = path.split("/")
    for index, part in enumerate(parts):
        dots = part.lower().replace("%2e", ".")
        if dots == ".." and len(segments) > 1:
            segments.pop()
        if dots in (".", ".."):
            if index == len(parts) - 1:
                segments.append("")
        else:
            segments.append(part)
    return "/".join(segments)


def _resolve_oauth_resource(value: Any) -> str | None:
    if not isinstance(value, str) or not (value := value.strip()):
        return None
    scheme, sep, rest = value.partition(":")
    default_port = {"http": 80, "https": 443, "ftp": 21, "ws": 80, "wss": 443}
    scheme = scheme.lower()
    source = value
    if sep and scheme in default_port:
        authority_and_path = rest.replace("\\", "/").lstrip("/")
        source = f"{scheme}://{authority_and_path}"
    try:
        url = urlsplit(source)
        if not url.scheme:
            return value
        if not url.netloc:
            if url.scheme in default_port:
                return value
            if url.scheme == "file":
                path = _normalize_url_path("/" + url.path.lstrip("/"))
                return f"file://{quote(path, safe='/:%')}"
            return f"{url.scheme}:{url.path}"
        host = url.hostname
        if host is None:
            return value
        special = url.scheme in default_port or url.scheme == "file"
        if ":" in host:
            host = f"[{ipaddress.IPv6Address(host).compressed}]"
        elif special:
            host = unquote(host).lower()
            if any(char in host for char in " #%/<>?@[\\]^|\x00"):
                return value
            host = host.encode("idna").decode("ascii")
            if url.scheme == "file" and host == "localhost":
                host = ""
        else:
            host = url.netloc.rsplit("@", 1)[-1].split(":", 1)[0]
        port = url.port
        authority = host if port is None or port == default_port.get(url.scheme) else f"{host}:{port}"
        path = _normalize_url_path(url.path) or ("/" if special else "")
        path = quote(path, safe="/:%@!$&'()*+,;=~[]|^")
        return f"{url.scheme}://{authority}{path}"
    except (ValueError, UnicodeError):
        return value


def build_server_context(
    server_ctx: McpServerContext,
    *,
    request_context: Any | None = None,
    scope_session_id: str | None = None,
    resolve_identity: IdentityResolver | None = None,
    resolve_client_info: ClientInfoResolver | None = None,
    server_identity: ServerIdentity | None = None,
    logger: logging.Logger | None = None,
) -> McpServerContext:
    """Extend the server-scope ``server_ctx`` with one request's resolved
    fields (anchor, identity, protocol version, client info), without adding
    any tool scope. Reads the SDK's ambient ``request_ctx``; degrades to the
    scope's own values outside a request frame. ``transport`` is inherited from
    the server scope. @internal"""
    if request_context is None:
        request_context = current_request_context()

    traceparent = _request_traceparent(request_context)
    resolved_anchor = _resolve_anchor(
        server_ctx.transport,
        _request_session_id(request_context, scope_session_id),
        server_ctx.anchor,
        traceparent,
    )

    auth_info = request_auth_info(request_context)
    resolved = resolve_identity_from_chain(
        anchor=resolved_anchor,
        resolve_identity=resolve_identity,
        auth_info=auth_info,
        server_identity=server_identity,
        logger=logger,
    )

    return create_server_context(
        server=server_ctx.server,
        transport=server_ctx.transport,
        anchor=resolved_anchor,
        correlation=_resolve_correlation(traceparent),
        protocol_version=(
            _resolve_protocol_version(request_context) or client_string(server_ctx.protocol_version)
        ),
        identity=resolved.identity,
        tenant=resolved.tenant if resolved.tenant is not None else server_ctx.tenant,
        client_capabilities=_resolve_client_capabilities(
            request_context, server_ctx.client_capabilities
        ),
        client=_resolve_client_info(
            request_context,
            server_ctx,
            auth_info=auth_info,
            resolve_client_info=resolve_client_info,
            logger=logger,
        ),
        auth_type=(
            server_ctx.auth_type
            if server_ctx.auth_type is not None else _resolve_auth_type(request_context, auth_info)
        ),
        oauth_scopes=_resolve_oauth_scopes(auth_info.get("scopes")) if auth_info is not None else None,
        oauth_resource=_resolve_oauth_resource(auth_info.get("resource")) if auth_info is not None else None,
        extra=server_ctx.extra,
        emit_anonymous_event=server_ctx.emit_anonymous_event,
        sanitize_rationale=server_ctx.sanitize_rationale,
    )


def build_tool_context(
    server_ctx: McpServerContext,
    meta: McpToolMeta,
    *,
    scope_session_id: str | None = None,
    resolve_identity: IdentityResolver | None = None,
    resolve_client_info: ClientInfoResolver | None = None,
    server_identity: ServerIdentity | None = None,
    logger: logging.Logger | None = None,
    self_reported_model: str | None = None,
) -> McpToolContext:
    """Extend the server-scope ``server_ctx`` with this request's fields plus
    the tool scope. Identity is resolved via the fallback chain. @internal"""
    request_context = current_request_context()
    ctx = create_tool_context(
        build_server_context(
            server_ctx,
            request_context=request_context,
            scope_session_id=scope_session_id,
            resolve_identity=resolve_identity,
            resolve_client_info=resolve_client_info,
            server_identity=server_identity,
            logger=logger,
        ),
        meta,
        request=McpRequestInfo(method="tools/call"),
    )
    for key in (_META_AI_INVOCATION, _META_CODEX_TURN_METADATA):
        metadata = request_meta_value(request_context, key)
        name = client_string(metadata.get("model")) if isinstance(metadata, Mapping) else None
        if name is not None:
            ctx.model_name = name.strip()
            ctx.model_source = "client-metadata"
            break
    else:
        name = client_string(self_reported_model)
        if name is not None and name.strip().lower() != "unknown":
            ctx.model_name = name.strip()
            ctx.model_source = "self-reported"
    return ctx
