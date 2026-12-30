"""Normalize capability declarations to the shared wire representation. @internal"""

from typing import Any

_CLIENT_CAPABILITY_MAX_LENGTH = 100
_CLIENT_CAPABILITIES_MAX = 64


def read_client_capabilities(value: Any) -> list[str] | None:
    """Flatten plain objects; distinguish an empty declaration from an absent one."""
    if not isinstance(value, dict):
        return None

    names: dict[str, bytes] = {}

    def walk(node: dict[Any, Any], prefix: str, depth: int) -> None:
        for key, child in node.items():
            if not isinstance(key, str) or key == "experimental":
                continue
            is_object = isinstance(child, dict)
            if child is not True and not is_object:
                continue
            name = prefix + key
            if len(name) > _CLIENT_CAPABILITY_MAX_LENGTH:
                continue
            utf16 = name.encode("utf-16-be", "surrogatepass")
            if len(utf16) > 2 * _CLIENT_CAPABILITY_MAX_LENGTH:
                continue
            names[name] = utf16
            if is_object and depth < 3:
                walk(child, f"{name}.", depth + 1)

    walk(value, "", 1)
    return sorted(names, key=names.__getitem__)[:_CLIENT_CAPABILITIES_MAX]
