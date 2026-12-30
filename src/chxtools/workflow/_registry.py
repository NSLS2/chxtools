# upstream_tool/_registry.py
from __future__ import annotations

from collections.abc import Callable

# ---------- the global mutable store ----------
_WORKFLOW_REGISTRY: dict[str, Callable] = {}


def _register(name: str, fn: Callable) -> None:
    """Add a function to the workflow registry."""
    if name in _WORKFLOW_REGISTRY:
        raise ValueError(f"Workflow name {name!r} already registered.")
    _WORKFLOW_REGISTRY[name] = fn


def snapshot() -> dict[str, Callable]:
    """Return a *copy* of the registry thats safe for external callers."""
    return dict(_WORKFLOW_REGISTRY)


def clear() -> None:               # handy for unit‑tests
    _WORKFLOW_REGISTRY.clear()
