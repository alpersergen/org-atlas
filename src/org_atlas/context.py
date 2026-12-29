"""Request-scoped identity context shared between HTTP middleware and MCP tools."""

from __future__ import annotations

from contextvars import ContextVar

from org_atlas.models import Principal

_current_principal: ContextVar[Principal | None] = ContextVar(
    "org_atlas_current_principal", default=None
)


def set_current_principal(principal: Principal | None):
    """Set the active Principal for the current async context and return a reset token."""
    return _current_principal.set(principal)


def reset_current_principal(token) -> None:
    """Restore the previous Principal context."""
    _current_principal.reset(token)


def get_current_principal() -> Principal:
    """Return the authenticated Principal for the active request, or raise."""
    principal = _current_principal.get()
    if principal is None:
        raise RuntimeError("No authenticated principal is bound to the current request context.")
    return principal
