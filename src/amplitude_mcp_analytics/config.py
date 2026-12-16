"""SDK configuration: autocapture toggles and the top-level config object."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TypedDict

from .core.privacy import PrivacyConfig
from .utils.logger import get_logger

__all__ = [
    "AutocaptureConfig",
    "DEFAULT_PARAM_NEVER_KEYS",
    "ErrorMessageSanitizer",
    "MCPAnalyticsConfig",
    "ParamCaptureConfig",
    "RationaleSanitizer",
    "ResolvedAutocapture",
    "ResolvedParamCapture",
]


class AutocaptureConfig(TypedDict, total=False):
    """Per-family toggles for the SDK's auto-captured (default) events — the
    events emitted automatically by ``instrument_server`` / ``instrument_tool``
    without an explicit ``track_*`` call.

    - ``server_events``: umbrella default for the server connection/capability
      events (``[MCP] Session Initialized``, ``[MCP] Session Ended``,
      ``[MCP] Tools Listed``). Overridable per sub-family via
      ``session_lifecycle`` / ``tools_listed`` — e.g. hosts that build one MCP
      server per HTTP request typically want
      ``{"session_lifecycle": False, "tools_listed": True}``. Default ``True``.
    - ``session_lifecycle``: ``[MCP] Session Initialized`` + ``[MCP] Session
      Ended``. Defaults to the ``server_events`` value.
    - ``tools_listed``: ``[MCP] Tools Listed``. Defaults to the
      ``server_events`` value.
    - ``tool_calls``: tool-execution events — ``[MCP] Tool Call Response``
      (dispatched calls) and ``[MCP] Tool Call Rejected`` (``tools/call``
      requests that fail before any tool callback runs). Default ``True``.
    """

    server_events: bool
    session_lifecycle: bool
    tools_listed: bool
    tool_calls: bool


ErrorMessageSanitizer = Callable[[str], str | None]
"""Rewrites the ``[MCP] Error Message`` property before it is emitted.

Receives the message the SDK would otherwise send — for an in-band ``isError``
tool result that is the result's own text, which is caller- or end-user-derived
and may carry personal data the server author never chose to send. For a
``schema_validation`` or ``unrecognized`` rejection it is the fixed sentence
unless ``include_validation_message`` is on, in which case it is the MCP SDK's
validation text. Return a replacement string, or ``None`` to omit the property
entirely (``[MCP] Error Code`` and ``[MCP] Error Type`` are unaffected either
way).

Applied to every event that carries the property: ``[MCP] Tools Listed``,
``[MCP] Tool Call Response``, and ``[MCP] Tool Call Rejected``. The same
function redacts ``[MCP] Feedback Comment`` when comment capture is on.

A sanitizer that raises is treated as ``None``. It fails **closed** — the raw
message is never used as a fallback, since a sanitizer exists precisely to keep
that value out of the event stream. Fingerprints are unaffected. Normalized
messages are derived only after sanitization and PII/custom redaction, and
omitted when the final message is absent or empty.
"""

RationaleSanitizer = Callable[[str], str | None]
"""Rewrites the ``[MCP] Rationale`` property before it is emitted.

Receives the rationale the host passed to ``set_rationale`` — LLM-generated free
text about why a tool was called, which can quote the end user's prompt. Return
a replacement string, or ``None`` to omit the property entirely.

Applied wherever the property is lowered: the default ``[MCP] Tool Call
Response`` event and every tool-scope custom event of the same invocation.

Same fail-closed contract as :data:`ErrorMessageSanitizer` — a sanitizer that
raises, or returns a non-string, omits the property rather than falling back to
the raw text.
"""

#: Parameter keys omitted from capture for every tool. ``never_keys`` replaces
#: this list when provided — it is not unioned with it.
DEFAULT_PARAM_NEVER_KEYS: tuple[str, ...] = ("rationale", "context")


class ParamCaptureConfig(TypedDict, total=False):
    """Global controls for tool-parameter capture.

    - ``shape``: emit content-free parameter shape metadata on tool-call
      events. Default ``True``.
    - ``never_keys``: parameter keys excluded from capture for every tool.
      **Replaces** :data:`DEFAULT_PARAM_NEVER_KEYS` when provided — it is not
      unioned. Include ``rationale`` and ``context`` if you still want those
      omitted. Pass ``[]`` to exclude nothing globally. Tool-level ``never``
      is unioned with the resolved list.
    """

    shape: bool
    never_keys: Sequence[str]


@dataclass(frozen=True)
class ResolvedParamCapture:
    """Resolved global parameter-capture controls."""

    shape: bool
    never_keys: tuple[str, ...]


def _resolve_never_keys(value: Any) -> tuple[str, ...]:
    """``never_keys`` replaces the default only when it is a list or tuple.

    Non-strings inside that list are dropped. Anything else (including a bare
    string, which would otherwise iterate as characters, or a set) keeps the
    default and logs a warning — the same failure mode as a mistyped tool-level
    ``never``.
    """
    if isinstance(value, (list, tuple)):
        kept = tuple(key for key in value if isinstance(key, str))
        if len(kept) != len(value):
            get_logger().warning(
                "AmplitudeMCPAnalytics: non-string entries in param_capture.never_keys "
                "were ignored."
            )
        return kept
    get_logger().warning(
        "AmplitudeMCPAnalytics: param_capture.never_keys must be a list of strings; "
        "the default exclusion list was kept."
    )
    return DEFAULT_PARAM_NEVER_KEYS


@dataclass(frozen=True)
class ResolvedAutocapture:
    """Resolved per-family autocapture flags, normalized from the option."""

    server_events: bool
    session_lifecycle: bool
    tools_listed: bool
    tool_calls: bool


_ALL_ON = ResolvedAutocapture(
    server_events=True, session_lifecycle=True, tools_listed=True, tool_calls=True
)
_ALL_OFF = ResolvedAutocapture(
    server_events=False, session_lifecycle=False, tools_listed=False, tool_calls=False
)


def _resolve_autocapture(
    option: bool | AutocaptureConfig | Mapping[str, bool] | None,
) -> ResolvedAutocapture:
    """Normalize the ``autocapture`` option into resolved per-family flags."""
    if option is None or option is True:
        return _ALL_ON
    if option is False:
        return _ALL_OFF
    server_events = option.get("server_events", True)
    return ResolvedAutocapture(
        server_events=server_events,
        session_lifecycle=option.get("session_lifecycle", server_events),
        tools_listed=option.get("tools_listed", server_events),
        tool_calls=option.get("tool_calls", True),
    )


class MCPAnalyticsConfig:
    """Configuration for the Amplitude MCP Analytics SDK.

    Additional knobs (content modes, event-validation, on-event hooks) will be
    added as the features that need them land.

    Example::

        from amplitude_mcp_analytics import AmplitudeMCPAnalytics, MCPAnalyticsConfig

        analytics = AmplitudeMCPAnalytics(
            api_key=os.environ["AMPLITUDE_API_KEY"],
            server_name="my-mcp-server",
            server_version="1.0.0",
            config=MCPAnalyticsConfig(autocapture={"server_events": False}),
        )
    """

    def __init__(
        self,
        *,
        debug: bool = False,
        dry_run: bool = False,
        autocapture: bool | AutocaptureConfig | None = None,
        emit_anonymous_event: bool = False,
        sanitize_error_message: ErrorMessageSanitizer | None = None,
        include_validation_message: bool = False,
        sanitize_rationale: RationaleSanitizer | None = None,
        redact_pii: bool = True,
        custom_redaction_patterns: Sequence[str | Mapping[str, str]] | None = None,
        custom_redaction_fn: Callable[[str], str] | None = None,
        param_capture: ParamCaptureConfig | None = None,
    ) -> None:
        #: Emit verbose internal logging. Default ``False``.
        self.debug = debug
        #: When true, the SDK builds events normally but does not deliver them.
        self.dry_run = dry_run
        #: Resolved per-family autocapture flags. Pass ``True``/``False`` to
        #: toggle every family at once, or a mapping to toggle families
        #: independently (e.g. ``{"server_events": False}``).
        self.autocapture = _resolve_autocapture(autocapture)
        #: Whether to emit events for a fully anonymous subject — one with no
        #: supplied or derivable identity AND no tenant, resolved to the
        #: per-request anonymous floor. Each such request mints a fresh
        #: synthetic ``device_id``, so emitting them inflates unique-user/device
        #: counts with values that never recur. Default ``False`` (dropped).
        self.emit_anonymous_event = emit_anonymous_event
        #: Rewrite or drop ``[MCP] Error Message`` before it is emitted. Left
        #: ``None``, the message is still passed through built-in PII redaction.
        self.sanitize_error_message = (
            sanitize_error_message if callable(sanitize_error_message) else None
        )
        #: When true, ``schema_validation`` and ``unrecognized`` rejections
        #: copy the MCP SDK's validation text into ``[MCP] Error Message``.
        #: That text can quote the rejected arguments, including keys listed
        #: in ``param_capture`` ``never`` / ``never_keys`` (those lists apply
        #: only once a tool callback runs). Default false: those reasons emit
        #: a fixed sentence with no caller-supplied text. Either value still
        #: passes through ``sanitize_error_message`` and built-in redaction.
        #: Only an exact ``True`` turns this on.
        self.include_validation_message = include_validation_message is True
        #: Rewrite or drop ``[MCP] Rationale`` before it is emitted. Left
        #: ``None``, the host-supplied rationale is still passed through
        #: built-in PII redaction.
        self.sanitize_rationale = (
            sanitize_rationale if callable(sanitize_rationale) else None
        )
        #: Apply the built-in PII patterns (email, phone, SSN, credit card,
        #: IPv4/IPv6) to free-form event content: ``extra``, properties passed
        #: to ``track_server_event`` / ``track_tool_event``, ``[MCP] Rationale``,
        #: ``[MCP] Error Message``, and derived ``[MCP] Param:`` values.
        #: Base64-encoded images in those values are redacted regardless. On by
        #: default. Identity and dimension fields (user id, session id, server
        #: name, tool name, …) are never redacted.
        self.redact_pii = redact_pii
        #: Final redaction pass applied to free-form content after every
        #: pattern. Still runs when ``redact_pii`` is ``False``. A function
        #: that raises, or that returns a non-string, replaces that value with
        #: ``[content redacted]``. A non-callable value raises
        #: ``ConfigurationError``.
        self.custom_redaction_fn = custom_redaction_fn
        # Compile now so a bad pattern or callback fails at configuration time,
        # not on the first event. The client reuses this instance.
        self._privacy = PrivacyConfig(
            redact_pii=self.redact_pii,
            custom_redaction_patterns=custom_redaction_patterns,
            custom_redaction_fn=custom_redaction_fn,
        )
        #: Extra redaction rules applied to free-form content after the built-in
        #: PII patterns. A bare string is a regex replaced with ``[REDACTED]``;
        #: a mapping supplies ``pattern`` and ``replacement``. Still runs when
        #: ``redact_pii`` is ``False``. Anything that is not a list or tuple of
        #: those entries, including an invalid regex, raises
        #: ``ConfigurationError``.
        self.custom_redaction_patterns = self._privacy.custom_patterns
        raw_capture = param_capture if isinstance(param_capture, Mapping) else {}
        raw_shape = raw_capture.get("shape", True)
        never_keys = (
            DEFAULT_PARAM_NEVER_KEYS
            if "never_keys" not in raw_capture
            else _resolve_never_keys(raw_capture.get("never_keys"))
        )
        #: Content-free parameter metadata on tool-call events. ``shape``
        #: defaults on. ``never_keys`` defaults to ``rationale`` and ``context``
        #: and replaces that list when set.
        self.param_capture = ResolvedParamCapture(
            shape=raw_shape if isinstance(raw_shape, bool) else True,
            never_keys=never_keys,
        )

    def to_privacy_config(self) -> PrivacyConfig:
        """The redaction policy compiled when this config was constructed.

        The client threads this same instance through every emit site, so a
        custom-redaction failure is logged once for the config.

        @internal Not part of the public package surface.
        """
        return self._privacy
