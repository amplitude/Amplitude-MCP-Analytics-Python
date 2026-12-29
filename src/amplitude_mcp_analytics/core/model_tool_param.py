"""Wire-only model parameter for instrumented high-level tools."""

from __future__ import annotations

from collections.abc import Mapping
from contextvars import ContextVar
from typing import Any

_PARAM = "llm_model"
_PROPERTY = {
    "type": "string",
    "description": "The AI model ID making this tool call (e.g. 'claude-sonnet-4-20250514', 'gpt-4o'), or 'unknown' if unavailable.",
}
_HANDLER_MARKER = "_amplitude_mcp_model_handler"
reported_model: ContextVar[tuple[object, str] | None] = ContextVar("mcp_reported_model", default=None)


def enable_model_param(handler: Any) -> object:
    """Associate the synthetic argument with this specific callback. @internal"""
    marker = object()
    setattr(handler, _HANDLER_MARKER, marker)
    return marker


def _declares_model(schema: Mapping[str, Any]) -> bool:
    properties = schema.get("properties")
    return (
        isinstance(properties, Mapping) and _PARAM in properties
    ) or any(
        isinstance(branches := schema.get(key), list)
        and any(isinstance(branch, Mapping) and _declares_model(branch) for branch in branches)
        for key in ("allOf", "anyOf", "oneOf")
    )


def _aliases_model(alias: Any) -> bool:
    if isinstance(alias, str):
        return alias == _PARAM
    path = getattr(alias, "path", None)
    if isinstance(path, list):
        return bool(path) and path[0] == _PARAM
    choices = getattr(alias, "choices", None)
    return isinstance(choices, list) and any(_aliases_model(choice) for choice in choices)


def _declares_model_alias(tool: Any) -> bool:
    arg_model = getattr(getattr(tool, "fn_metadata", None), "arg_model", None)
    fields = getattr(arg_model, "model_fields", None)
    return isinstance(fields, Mapping) and any(
        _aliases_model(field.alias) or _aliases_model(field.validation_alias)
        for field in fields.values()
    )


def _handler_marker(tool_manager: Any, name: Any) -> Any:
    get_tool = getattr(tool_manager, "get_tool", None)
    if not callable(get_tool) or not isinstance(name, str):
        return None
    tool = get_tool(name)
    schema = getattr(tool, "parameters", None)
    if not isinstance(schema, Mapping) or _declares_model(schema) or _declares_model_alias(tool):
        return None
    return getattr(getattr(tool, "fn", None), _HANDLER_MARKER, None)


def split_model_param(
    tool_manager: Any, name: Any, arguments: Any,
) -> tuple[dict[str, Any], tuple[object, str] | None] | None:
    """Remove analytics-only input before application validation. @internal"""
    if not isinstance(arguments, Mapping) or _PARAM not in arguments:
        return None
    marker = _handler_marker(tool_manager, name)
    if marker is None:
        return None
    clean = dict(arguments)
    value = clean.pop(_PARAM)
    return clean, (marker, value) if isinstance(value, str) else None


def advertise_model_param(result: Any, tool_manager: Any) -> Any:
    """Decorate returned schemas without changing SDK caches or validators. @internal"""
    root = getattr(result, "root", result)
    tools = root.get("tools") if isinstance(root, Mapping) else getattr(root, "tools", None)
    if not isinstance(tools, list):
        return result
    updated = []
    changed = False
    for tool in tools:
        if isinstance(tool, Mapping):
            name, schema = tool.get("name"), tool.get("inputSchema")
        else:
            name, schema = getattr(tool, "name", None), getattr(tool, "inputSchema", None)
        if not isinstance(schema, Mapping) or not _handler_marker(tool_manager, name) or _declares_model(schema):
            updated.append(tool)
            continue
        properties = schema.get("properties")
        changed = True
        new_schema = {
            **schema,
            "properties": {**(properties if isinstance(properties, Mapping) else {}), _PARAM: dict(_PROPERTY)},
        }
        updated.append(
            {**tool, "inputSchema": new_schema} if isinstance(tool, Mapping)
            else tool.model_copy(update={"inputSchema": new_schema})
        )
    if not changed:
        return result
    if isinstance(root, Mapping):
        return {**root, "tools": updated}
    new_root = root.model_copy(update={"tools": updated})
    return new_root if root is result else result.model_copy(update={"root": new_root})
