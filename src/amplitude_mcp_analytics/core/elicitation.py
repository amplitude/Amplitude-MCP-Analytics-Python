"""Observe elicitation round trips without retaining any elicitation payload. @internal"""

from __future__ import annotations

import functools
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ..context.types import McpServerContext
from ..errors import classify_error

_MAX_PENDING_ELICITATIONS = 1024


@dataclass(frozen=True)
class ElicitationOutcome:
    """Payload-free fields for the elicitation event. @internal"""

    duration_ms: float
    mode: str | None
    action: str | None = None
    error_type: str | None = None
    error_code: str | None = None


@dataclass(frozen=True)
class _Pending:
    start: float
    mode: str | None
    ctx: McpServerContext


def _message(item: Any) -> Any:
    msg = getattr(item, "message", None)
    return getattr(msg, "root", msg)


def _mode(params: Any) -> str | None:
    value = params.get("mode") if isinstance(params, Mapping) else getattr(params, "mode", None)
    return value if isinstance(value, str) and value in ("form", "url") else None


def _action(result: Any) -> str | None:
    value = result.get("action") if isinstance(result, Mapping) else getattr(result, "action", None)
    return value if isinstance(value, str) and value in ("accept", "decline", "cancel") else None


def _failure(start: float, mode: str | None, error: BaseException) -> ElicitationOutcome:
    classified = classify_error(error)
    return ElicitationOutcome(
        (time.perf_counter() - start) * 1000, mode,
        error_type=classified.type, error_code=classified.code,
    )


def observe_session(
    session: Any,
    get_context: Callable[[], McpServerContext | None],
    on_complete: Callable[[McpServerContext, ElicitationOutcome], None],
) -> None:
    """Wrap a v2 request's session, including sessions created outside run(). @internal"""
    send_request = session.send_request
    if getattr(send_request, "_amplitude_mcp_elicitation", False):
        return

    @functools.wraps(send_request)
    async def send(request: Any, *args: Any, **kwargs: Any) -> Any:
        ctx = None
        start = 0.0
        mode = None
        try:
            message = getattr(request, "root", request)
            if getattr(message, "method", None) == "elicitation/create":
                ctx = get_context()
                mode = _mode(getattr(message, "params", None))
                start = time.perf_counter()
        except Exception:
            ctx = None
        try:
            result = await send_request(request, *args, **kwargs)
        except BaseException as error:
            if ctx is not None:
                try:
                    on_complete(ctx, _failure(start, mode, error))
                except Exception:
                    pass
            raise
        if ctx is not None:
            try:
                on_complete(ctx, ElicitationOutcome(
                    (time.perf_counter() - start) * 1000, mode, _action(result),
                ))
            except Exception:
                pass
        return result

    send.__dict__["_amplitude_mcp_elicitation"] = True
    session.send_request = send


class ElicitationObserver:
    """Pair outgoing requests and incoming replies within one connection. @internal"""

    def __init__(
        self,
        get_context: Callable[[], McpServerContext | None],
        on_complete: Callable[[McpServerContext, ElicitationOutcome], None],
    ) -> None:
        self._get_context = get_context
        self._on_complete = on_complete
        self._pending: dict[int | str, _Pending] = {}

    def sending(self, item: Any) -> int | str | None:
        message = _message(item)
        if getattr(message, "method", None) != "elicitation/create":
            return None
        request_id = getattr(message, "id", None)
        if not isinstance(request_id, (int, str)) or isinstance(request_id, bool):
            return None
        ctx = self._get_context()
        if ctx is None:
            return None
        self._pending.pop(request_id, None)
        if len(self._pending) >= _MAX_PENDING_ELICITATIONS:
            del self._pending[next(iter(self._pending))]
        self._pending[request_id] = _Pending(
            time.perf_counter(), _mode(getattr(message, "params", None)), ctx
        )
        return request_id

    def received(self, item: Any) -> None:
        message = _message(item)
        if getattr(message, "method", None) is not None:
            return
        request_id = getattr(message, "id", None)
        if not isinstance(request_id, (int, str)) or isinstance(request_id, bool):
            return
        error = getattr(message, "error", None)
        result = getattr(message, "result", None)
        if error is None and not isinstance(result, Mapping):
            return
        pending = self._pending.pop(request_id, None)
        if pending is None:
            return
        duration = (time.perf_counter() - pending.start) * 1000
        if error is not None:
            code = getattr(error, "code", None)
            self._on_complete(pending.ctx, ElicitationOutcome(
                duration, pending.mode, error_type="thrown_exception",
                error_code=str(code) if type(code) is int else None,
            ))
        else:
            self._on_complete(pending.ctx, ElicitationOutcome(
                duration, pending.mode, _action(result),
            ))

    def send_failed(self, request_id: int | str, error: BaseException) -> None:
        pending = self._pending.pop(request_id, None)
        if pending is not None:
            self._on_complete(pending.ctx, _failure(pending.start, pending.mode, error))
