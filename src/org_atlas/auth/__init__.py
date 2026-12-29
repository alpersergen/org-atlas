"""Pluggable authentication providers for Org Atlas."""

from org_atlas.auth.base import AuthProvider, AuthenticationError
from org_atlas.auth.local import LocalApiKeyAuthProvider
from org_atlas.auth.oidc import (
    AwsCognitoAuthProvider,
    AzureEntraAuthProvider,
    GcpIdentityAuthProvider,
    OidcJwtAuthProvider,
)

__all__ = [
    "AuthProvider",
    "AuthenticationError",
    "LocalApiKeyAuthProvider",
    "OidcJwtAuthProvider",
    "AzureEntraAuthProvider",
    "AwsCognitoAuthProvider",
    "GcpIdentityAuthProvider",
]
