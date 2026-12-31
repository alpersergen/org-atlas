"""Entry-point based provider discovery for auth, storage, and embeddings."""

from __future__ import annotations

from importlib.metadata import entry_points
from typing import Any


def load_provider_class(group: str, name: str) -> type[Any]:
    """Load a registered provider class by entry-point group and name.

    Third-party packages can extend Org Atlas by declaring entry points in
    their own ``pyproject.toml`` under:
      - ``org_atlas.auth``
      - ``org_atlas.storage``
      - ``org_atlas.embeddings``
      - ``org_atlas.search``
      - ``org_atlas.connectors``
    """
    discovered = entry_points(group=group)
    for ep in discovered:
        if ep.name == name:
            return ep.load()

    # Fallback: allow dotted "module:ClassName" directly for rapid local prototyping
    if ":" in name:
        module_name, attr_name = name.split(":", 1)
        module = __import__(module_name, fromlist=[attr_name])
        return getattr(module, attr_name)

    available = sorted(ep.name for ep in discovered)
    raise ValueError(
        f"Unknown provider '{name}' in group '{group}'. "
        f"Available entry points: {available or ['(none — install org-atlas package)']}"
    )


def list_providers(group: str) -> list[str]:
    """Return all registered provider names for an entry-point group."""
    return sorted(ep.name for ep in entry_points(group=group))
