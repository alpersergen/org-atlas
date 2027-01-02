"""Generic OIDC / JWT auth provider for enterprise identity providers.

Works out of the box with any standards-compliant OIDC issuer once installed
with `pip install "org-atlas[oidc]"`:
  - Microsoft Entra ID (Azure AD)
  - AWS Cognito / IAM Identity Center OIDC
  - Google Cloud Identity Platform / Workspace OIDC
  - Okta, Auth0, Keycloak
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

from org_atlas.auth.base import AuthenticationError
from org_atlas.auth.local import extract_bearer_token
from org_atlas.config import Settings
from org_atlas.models import Principal
from org_atlas.storage.base import OrgStore


class OidcJwtAuthProvider:
    """Validates Bearer JWT access/ID tokens against an OIDC JWKS endpoint."""

    name = "oidc"

    def __init__(self, settings: Settings, store: OrgStore | None = None) -> None:
        self.settings = settings
        self.store = store
        self._jwks_client: Any = None
        if not settings.oidc_issuer or not settings.oidc_jwks_url:
            raise ValueError(
                "OidcJwtAuthProvider requires ORG_ATLAS_OIDC_ISSUER and ORG_ATLAS_OIDC_JWKS_URL."
            )
        self._jwks_url: str = settings.oidc_jwks_url
        if not settings.oidc_audience and not settings.oidc_allow_missing_audience:
            raise ValueError(
                "OidcJwtAuthProvider requires ORG_ATLAS_OIDC_AUDIENCE "
                "(or set ORG_ATLAS_OIDC_ALLOW_MISSING_AUDIENCE=true to disable audience verification)."
            )

    def _get_jwt_modules(self) -> tuple[Any, Any]:
        try:
            import jwt
            from jwt import PyJWKClient
        except ImportError as exc:
            raise RuntimeError(
                'OIDC auth requires optional dependency: pip install "org-atlas[oidc]"'
            ) from exc
        if self._jwks_client is None:
            self._jwks_client = PyJWKClient(self._jwks_url)
        return jwt, self._jwks_client

    def authenticate(self, headers: Mapping[str, str]) -> Principal:
        token = extract_bearer_token(headers)
        if not token:
            raise AuthenticationError("Missing Authorization: Bearer <jwt> header.")

        jwt, jwks_client = self._get_jwt_modules()
        try:
            signing_key = jwks_client.get_signing_key_from_jwt(token)
            decode_kwargs: dict[str, Any] = {
                "algorithms": ["RS256", "ES256"],
                "issuer": self.settings.oidc_issuer,
            }
            if self.settings.oidc_audience:
                decode_kwargs["audience"] = self.settings.oidc_audience
            else:
                decode_kwargs["options"] = {"verify_aud": False}
            claims = jwt.decode(token, signing_key.key, **decode_kwargs)
        except Exception as exc:  # pragma: no cover - depends on external IdP JWTs
            raise AuthenticationError(f"Invalid OIDC token: {exc}") from exc

        raw_handle = (
            claims.get(self.settings.oidc_handle_claim)
            or claims.get("email")
            or claims.get("sub")
        )
        if not raw_handle:
            raise AuthenticationError("Token is missing a usable identity claim.")

        handle = str(raw_handle).strip().lower().lstrip("@")
        roles_raw = claims.get("roles") or claims.get("groups") or ["member"]
        roles = [str(r) for r in roles_raw] if isinstance(roles_raw, list) else ["member"]
        return Principal(
            handle=handle,
            display_name=claims.get(self.settings.oidc_name_claim),
            email=claims.get(self.settings.oidc_email_claim),
            roles=roles,
            provider=self.name,
            claims=claims,
        )


class AzureEntraAuthProvider(OidcJwtAuthProvider):
    """Convenience OIDC provider pre-configured for Microsoft Entra ID (Azure AD)."""

    name = "azure_entra"

    def __init__(self, settings: Settings, store: OrgStore | None = None) -> None:
        if not settings.azure_tenant_id:
            raise ValueError(
                "AzureEntraAuthProvider requires ORG_ATLAS_AZURE_TENANT_ID."
            )
        tenant = settings.azure_tenant_id.strip()
        login_host = settings.azure_login_host.rstrip("/")
        derived = settings.model_copy(
            update={
                "oidc_issuer": settings.oidc_issuer
                or f"{login_host}/{tenant}/v2.0",
                "oidc_jwks_url": settings.oidc_jwks_url
                or f"{login_host}/{tenant}/discovery/v2.0/keys",
                "oidc_audience": settings.oidc_audience or settings.azure_client_id,
            }
        )
        super().__init__(derived, store=store)


class AwsCognitoAuthProvider(OidcJwtAuthProvider):
    """Convenience OIDC provider pre-configured for AWS Cognito User Pools."""

    name = "aws_cognito"

    def __init__(self, settings: Settings, store: OrgStore | None = None) -> None:
        if not settings.aws_cognito_user_pool_id:
            raise ValueError(
                "AwsCognitoAuthProvider requires ORG_ATLAS_AWS_COGNITO_USER_POOL_ID."
            )
        region = settings.aws_region.strip()
        pool_id = settings.aws_cognito_user_pool_id.strip()
        issuer = f"https://cognito-idp.{region}.amazonaws.com/{pool_id}"
        derived = settings.model_copy(
            update={
                "oidc_issuer": settings.oidc_issuer or issuer,
                "oidc_jwks_url": settings.oidc_jwks_url or f"{issuer}/.well-known/jwks.json",
                "oidc_audience": settings.oidc_audience or settings.aws_cognito_client_id,
                "oidc_handle_claim": settings.oidc_handle_claim
                if settings.oidc_handle_claim != "preferred_username"
                else "cognito:username",
            }
        )
        super().__init__(derived, store=store)


class GcpIdentityAuthProvider(OidcJwtAuthProvider):
    """Convenience OIDC provider pre-configured for Google Identity Platform / Firebase Auth."""

    name = "gcp_identity"

    def __init__(self, settings: Settings, store: OrgStore | None = None) -> None:
        if not settings.gcp_project_id:
            raise ValueError(
                "GcpIdentityAuthProvider requires ORG_ATLAS_GCP_PROJECT_ID."
            )
        project_id = settings.gcp_project_id.strip()
        derived = settings.model_copy(
            update={
                "oidc_issuer": settings.oidc_issuer
                or f"https://securetoken.google.com/{project_id}",
                "oidc_jwks_url": settings.oidc_jwks_url
                or "https://www.googleapis.com/service_accounts/v1/jwk/securetoken@system.gserviceaccount.com",
                "oidc_audience": settings.oidc_audience or project_id,
            }
        )
        super().__init__(derived, store=store)


def exchange_obo_token(
    settings: Settings,
    *,
    user_assertion: str,
    scope: str,
    http_client: httpx.Client | None = None,
) -> str:
    """Exchange an incoming Entra ID user JWT for a delegated downstream token (OBO)."""
    if not settings.azure_tenant_id or not settings.azure_client_id or not settings.azure_client_secret:
        raise ValueError(
            "Entra ID OBO requires ORG_ATLAS_AZURE_TENANT_ID, "
            "ORG_ATLAS_AZURE_CLIENT_ID, and ORG_ATLAS_AZURE_CLIENT_SECRET."
        )
    login_host = settings.azure_login_host.rstrip("/")
    token_url = f"{login_host}/{settings.azure_tenant_id.strip()}/oauth2/v2.0/token"
    form = {
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "client_id": settings.azure_client_id.strip(),
        "client_secret": settings.azure_client_secret,
        "assertion": user_assertion,
        "scope": scope,
        "requested_token_use": "on_behalf_of",
    }
    if http_client is not None:
        resp = http_client.post(token_url, data=form)
    else:
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(token_url, data=form)
    if resp.status_code != 200:
        detail = ""
        try:
            err = resp.json()
            detail = str(err.get("error_description") or err.get("error") or "")
        except ValueError:
            detail = f"HTTP {resp.status_code}"
        raise AuthenticationError(f"Entra ID OBO token exchange failed: {detail[:240]}")
    payload = resp.json()
    token = payload.get("access_token")
    if not isinstance(token, str) or not token:
        raise AuthenticationError("Entra ID OBO response did not include an access_token.")
    return token
