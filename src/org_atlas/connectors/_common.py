"""Shared helpers for HTTP-based connectors."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import httpx

_RETRY_STATUSES = (429, 502, 503, 504)


def request_with_retry(
    send: Callable[[], httpx.Response],
    *,
    attempts: int = 4,
    max_sleep: float = 30.0,
) -> httpx.Response:
    """Call ``send`` and retry throttled/transient responses, honoring ``Retry-After``."""
    resp = send()
    for attempt in range(1, attempts):
        if resp.status_code not in _RETRY_STATUSES:
            break
        try:
            delay = float(resp.headers.get("Retry-After", 2**attempt))
        except ValueError:
            delay = float(2**attempt)
        time.sleep(min(delay, max_sleep))
        resp = send()
    return resp


class IdentityResolver:
    """Maps external identities to Org Atlas handles and records the ones it cannot map."""

    def __init__(self, identity_map: dict[str, str] | None = None) -> None:
        self._map = {k.strip().lower(): v.strip().lower() for k, v in (identity_map or {}).items()}
        self.unresolved: dict[str, str] = {}

    def resolve(self, *candidates: Any, label: str = "") -> str | None:
        """Return the first mapped candidate, else the first email-looking candidate."""
        keys = [str(c).strip() for c in candidates if c]
        for key in keys:
            mapped = self._map.get(key.lower())
            if mapped:
                return mapped
        for key in keys:
            if "@" in key and not key.startswith("@") and " " not in key:
                return key.lower()
        if keys:
            self.unresolved.setdefault(keys[0], label or keys[0])
        return None

    def warnings(self, source: str) -> list[str]:
        return [
            f"{source}: no email/identity_map entry for {label!r} (id {key})"
            for key, label in sorted(self.unresolved.items())
        ]


def parse_codeowners(text: str) -> list[tuple[str, list[str]]]:
    """Parse a CODEOWNERS file into ``(pattern, owners)`` rules, ignoring comments."""
    rules: list[tuple[str, list[str]]] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) >= 2:
            rules.append((parts[0], parts[1:]))
    return rules
