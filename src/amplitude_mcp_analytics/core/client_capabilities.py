"""Normalize capability declarations to the shared wire representation. @internal"""

from typing import Any


def read_client_capabilities(value: Any) -> list[str] | None:
    """Flatten plain objects; distinguish an empty declaration from an absent one."""
    if not isinstance(value, dict):
        return None

    names: set[str] = set()

    def walk(node: dict[Any, Any], prefix: str, depth: int) -> None:
        for key, child in node.items():
            if not isinstance(key, str) or key == "experimental":
                continue
            is_object = isinstance(child, dict)
            if child is not True and not is_object:
                continue
            name = prefix + key
            names.add(name)
            if is_object and depth < 3:
                walk(child, f"{name}.", depth + 1)

    walk(value, "", 1)
    return sorted(names, key=lambda name: name.encode("utf-16-be", "surrogatepass"))
