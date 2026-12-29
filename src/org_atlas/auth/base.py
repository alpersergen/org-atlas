"""Authentication provider protocol and shared error type."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol, runtime_checkable

from org_atlas.models import Principal


class AuthenticationError(Exception):
    """Raised when an incoming request cannot be authenticated."""


@runtime_checkable
class AuthProvider(Protocol):
    """Protocol implemented by local token auth, OIDC, Azure Entra ID, AWS Cognito, GCP, etc."""

    name: str

    def authenticate(self, headers: Mapping[str, str]) -> Principal:
        """Validate request headers and return the authenticated Principal."""
        ...
