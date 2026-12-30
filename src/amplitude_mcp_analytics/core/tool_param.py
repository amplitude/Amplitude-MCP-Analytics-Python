"""Wire-only analytics parameters for instrumented high-level tools."""

from __future__ import annotations

from collections.abc import Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any
from urllib.parse import unquote

_COMBINATORS = ("allOf", "anyOf", "oneOf")
_reported: ContextVar[dict[str, tuple[object, str]] | None] = ContextVar(
    "mcp_reported_tool_params", default=None,
)


def _resolve_ref(root: Mapping[str, Any], ref: Any) -> Any:
    if not isinstance(ref, str) or not ref.startswith("#"):
        return None
    pointer = unquote(ref[1:])
    if not pointer:
        return root
    if not pointer.startswith("/"):
        return None
    value: Any = root
    for token in pointer[1:].split("/"):
        key = token.replace("~1", "/").replace("~0", "~")
        if isinstance(value, Mapping):
            value = value.get(key)
        elif isinstance(value, list) and key.isascii() and key.isdecimal():
            if (len(key) > 1 and key.startswith("0")) or len(key) > len(str(len(value))):
                return None
            index = int(key)
            if index >= len(value):
                return None
            value = value[index]
        else:
            return None
    return value


def _aliases_param(alias: Any, name: str) -> bool:
    if isinstance(alias, str):
        return alias == name
    path = getattr(alias, "path", None)
    if isinstance(path, list):
        return bool(path) and path[0] == name
    choices = getattr(alias, "choices", None)
    return isinstance(choices, list) and any(_aliases_param(choice, name) for choice in choices)


def _declares_alias(tool: Any, name: str) -> bool:
    arg_model = getattr(getattr(tool, "fn_metadata", None), "arg_model", None)
    fields = getattr(arg_model, "model_fields", None)
    return isinstance(fields, Mapping) and (
        name in fields
        or any(
            _aliases_param(field.alias, name) or _aliases_param(field.validation_alias, name)
            for field in fields.values()
        )
    )


class ToolParam:
    """A wire argument advertised only for eligible, instrumented tools. @internal"""

    def __init__(self, name: str, description: str, *, skip_combinators: bool = False) -> None:
        self.name = name
        self.property = {"type": "string", "description": description}
        self._marker = f"_amplitude_mcp_{name}_handler"
        self._skip_combinators = skip_combinators

    def enable(self, handler: Any) -> object:
        marker = object()
        setattr(handler, self._marker, marker)
        return marker

    def read(self, marker: object | None) -> str | None:
        values = _reported.get()
        capture = values.get(self.name) if values is not None else None
        return capture[1] if capture is not None and capture[0] is marker else None

    def skips_schema(self, root: Mapping[str, Any]) -> bool:
        visited: set[int] = set()

        def visit(schema: Any) -> bool:
            if not isinstance(schema, Mapping) or id(schema) in visited:
                return False
            visited.add(id(schema))
            properties = schema.get("properties")
            return (
                (isinstance(properties, Mapping) and self.name in properties)
                or (self._skip_combinators and any(key in schema for key in _COMBINATORS))
                or (self._skip_combinators and visit(_resolve_ref(root, schema.get("$ref"))))
                or any(
                    isinstance(branches := schema.get(key), list) and any(map(visit, branches))
                    for key in _COMBINATORS
                )
            )

        return visit(root)

    def handler_marker(self, tool_manager: Any, name: Any) -> Any:
        get_tool = getattr(tool_manager, "get_tool", None)
        if not callable(get_tool) or not isinstance(name, str):
            return None
        tool = get_tool(name)
        marker = getattr(getattr(tool, "fn", None), self._marker, None)
        if marker is None:
            return None
        schema = getattr(tool, "parameters", None)
        if (not isinstance(schema, Mapping) or self.skips_schema(schema)
            or _declares_alias(tool, self.name)):
            return None
        return marker


MODEL_PARAM = ToolParam(
    "llm_model",
    "The AI model ID making this tool call (e.g. 'claude-sonnet-4-20250514', 'gpt-4o'), "
    "or 'unknown' if unavailable.",
)
RATIONALE_PARAM = ToolParam(
    "rationale",
    "Brief explanation of why this tool is being called, used for server analytics. Refer to "
    'people or entities generically by role (e.g., "a user") and omit personal details, '
    "credentials, or direct user quotes.",
    skip_combinators=True,
)


@contextmanager
def capture_tool_params(
    params: tuple[ToolParam, ...], tool_manager: Any, name: Any, arguments: Any,
) -> Generator[dict[str, Any] | None]:
    """Strip eligible arguments and scope captured strings to this dispatch. @internal"""
    clean = None
    captured: dict[str, tuple[object, str]] = {}
    if isinstance(arguments, Mapping):
        for param in params:
            if param.name not in arguments:
                continue
            marker = param.handler_marker(tool_manager, name)
            if marker is None:
                continue
            if clean is None:
                clean = dict(arguments)
            value = clean.pop(param.name)
            if isinstance(value, str):
                captured[param.name] = (marker, value)
    token = _reported.set(captured)
    try:
        yield clean
    finally:
        _reported.reset(token)


def advertise_tool_params(
    result: Any, tool_manager: Any, params: tuple[ToolParam, ...],
) -> Any:
    """Decorate returned schemas without changing SDK caches or validators. @internal"""
    root = getattr(result, "root", result)
    tools = root.get("tools") if isinstance(root, Mapping) else getattr(root, "tools", None)
    if not params or not isinstance(tools, list):
        return result
    updated = []
    changed = False
    for tool in tools:
        if isinstance(tool, Mapping):
            name, schema = tool.get("name"), tool.get("inputSchema")
        else:
            name, schema = getattr(tool, "name", None), getattr(tool, "inputSchema", None)
        if not isinstance(schema, Mapping):
            updated.append(tool)
            continue
        additions = {
            param.name: dict(param.property)
            for param in params
            if not param.skips_schema(schema)
            and param.handler_marker(tool_manager, name) is not None
        }
        if not additions:
            updated.append(tool)
            continue
        properties = schema.get("properties")
        changed = True
        new_schema = {
            **schema,
            "properties": {
                **(properties if isinstance(properties, Mapping) else {}), **additions,
            },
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
