"""Emit the result of one outgoing elicitation request. @internal"""

import math
import re
from typing import Any

from ...config import ErrorMessageSanitizer
from ...context.types import McpServerContext, McpToolContext
from ...core.elicitation import ElicitationOutcome
from ...core.privacy import PrivacyConfig
from ...errors import compute_fingerprint
from ...types import AmplitudeClientLike
from ..constants import ELICITATION_COMPLETED
from ..constants import EVENT_PROPERTY_KEYS as K
from ..sanitize_error_message import sanitize_error_message
from ..track import track_server_event, track_tool_event
from ..types import TrackEventOptions

_FAILURE_MESSAGE = "Elicitation request failed"


def emit_elicitation_completed(
    amplitude: AmplitudeClientLike,
    ctx: McpServerContext,
    outcome: ElicitationOutcome,
    *,
    sanitize: ErrorMessageSanitizer | None,
    privacy: PrivacyConfig,
) -> None:
    properties: dict[str, Any] = {
        K["is_error"]: outcome.error_type is not None,
        K["response_duration"]: math.floor(outcome.duration_ms + 0.5),
    }
    if outcome.mode is not None:
        properties[K["elicitation_mode"]] = outcome.mode
    if (error_type := outcome.error_type) is not None:
        message = sanitize_error_message(_FAILURE_MESSAGE, sanitize)
        if message is not None:
            properties[K["error_message"]] = message
        code = outcome.error_code
        if code is not None and (error_type == "transport_error" or re.fullmatch(r"-?[0-9]+", code)):
            properties[K["error_code"]] = code
        properties[K["error_type"]] = error_type
        properties[K["error_fingerprint"]] = compute_fingerprint(error_type, _FAILURE_MESSAGE)
    elif outcome.action is not None:
        properties[K["elicitation_action"]] = outcome.action

    options = TrackEventOptions(privacy=privacy)
    if isinstance(ctx, McpToolContext):
        track_tool_event(amplitude, ctx, ELICITATION_COMPLETED, properties, options)
    else:
        track_server_event(amplitude, ctx, ELICITATION_COMPLETED, properties, options)
