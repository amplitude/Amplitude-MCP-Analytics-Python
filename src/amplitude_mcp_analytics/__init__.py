"""Amplitude MCP Analytics SDK — MCP server usage tracking for Amplitude.

Public surface (semver-governed; guarded by ``tests/test_smoke.py``). See
``PORTING.md`` for what is intentionally not exposed here and why.
"""

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _version

from .client import AmplitudeMCPAnalytics, create_feedback_tool_handler
from .config import (
    DEFAULT_PARAM_NEVER_KEYS,
    AutocaptureConfig,
    ErrorMessageSanitizer,
    MCPAnalyticsConfig,
    ParamCaptureConfig,
    RationaleFallback,
    RationaleSanitizer,
    ResolvedAutocapture,
    ResolvedParamCapture,
)
from .context import (
    AnchorType,
    ClientInfoResolver,
    IdentityResolvedFrom,
    IdentityResolver,
    McpAnchor,
    McpClientInfo,
    McpIdentity,
    McpRequestInfo,
    McpRequestMethod,
    McpServerContext,
    McpServerInfo,
    McpTenant,
    McpToolContext,
    McpToolMeta,
    McpTransport,
    ResolveClientInfoInput,
    SetIdentityInput,
    ToolParamCapture,
    create_server_context,
    create_tool_context,
    get_current_context,
    run_with_context,
    set_identity,
    set_rationale,
)
from .core.feedback_tool import (
    FEEDBACK_REASONS,
    FEEDBACK_TOOL_DEFINITION,
    FEEDBACK_TOOL_INSTRUCTIONS,
    FEEDBACK_TOOL_NAME,
    FeedbackInputJsonSchema,
    FeedbackJsonSchemaProperty,
    FeedbackReason,
    FeedbackToolAnnotations,
    FeedbackToolDefinition,
    RegisterFeedbackToolOptions,
    feedback_tool_definition,
    feedback_tool_instructions,
)
from .errors import (
    McpToolError,
    McpToolErrorType,
    build_tool_error,
    classify_error,
    tool_error_result,
)
from .testing import MockAmplitudeMCPAnalytics
from .tracking import (
    AmplitudeFields,
    DefaultServerFields,
    DefaultToolFields,
    TrackEventOptions,
    ctx_to_amplitude_fields,
    ctx_to_amplitude_fields_for_tool,
    should_emit,
)
from .tracking.track import track_server_event, track_tool_event
from .types import AmplitudeClientLike, AmplitudeEvent

# Sentinel for "this package is not installed, so there is no metadata to read".
# Bound through a name on purpose: release-please's python release type rewrites
# the first dotted-version string literal assigned to `__version__` in this file
# on every release, which would silently bump this fallback to the released
# version. `tests/test_release_workflows.py` locks the shape.
_UNINSTALLED_VERSION = "0.0.0"

try:
    __version__ = _version("amplitude-mcp-analytics")
except PackageNotFoundError:  # pragma: no cover — running from an uninstalled source tree
    __version__ = _UNINSTALLED_VERSION

__all__ = [
    "AmplitudeClientLike",
    "AmplitudeEvent",
    "AmplitudeFields",
    "AmplitudeMCPAnalytics",
    "AnchorType",
    "ClientInfoResolver",
    "AutocaptureConfig",
    "DEFAULT_PARAM_NEVER_KEYS",
    "DefaultServerFields",
    "DefaultToolFields",
    "ErrorMessageSanitizer",
    "FEEDBACK_REASONS",
    "FEEDBACK_TOOL_DEFINITION",
    "FEEDBACK_TOOL_INSTRUCTIONS",
    "FEEDBACK_TOOL_NAME",
    "FeedbackInputJsonSchema",
    "FeedbackJsonSchemaProperty",
    "FeedbackReason",
    "FeedbackToolAnnotations",
    "FeedbackToolDefinition",
    "IdentityResolvedFrom",
    "IdentityResolver",
    "MCPAnalyticsConfig",
    "McpAnchor",
    "McpClientInfo",
    "McpIdentity",
    "McpRequestInfo",
    "McpRequestMethod",
    "McpServerContext",
    "McpServerInfo",
    "McpTenant",
    "McpToolContext",
    "McpToolError",
    "McpToolErrorType",
    "McpToolMeta",
    "McpTransport",
    "MockAmplitudeMCPAnalytics",
    "ParamCaptureConfig",
    "RationaleFallback",
    "RationaleSanitizer",
    "ResolvedAutocapture",
    "RegisterFeedbackToolOptions",
    "ResolvedParamCapture",
    "ResolveClientInfoInput",
    "SetIdentityInput",
    "ToolParamCapture",
    "TrackEventOptions",
    "__version__",
    "build_tool_error",
    "classify_error",
    "create_feedback_tool_handler",
    "create_server_context",
    "create_tool_context",
    "feedback_tool_definition",
    "feedback_tool_instructions",
    "ctx_to_amplitude_fields",
    "ctx_to_amplitude_fields_for_tool",
    "get_current_context",
    "run_with_context",
    "set_identity",
    "set_rationale",
    "should_emit",
    "tool_error_result",
    "track_server_event",
    "track_tool_event",
]
