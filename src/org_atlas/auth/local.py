"""Local bearer API key auth provider backed by the OrgStore."""

from __future__ import annotations

from collections.abc import Mapping

from org_atlas.auth.base import AuthenticationError
from org_atlas.config import Settings
from org_atlas.models import Principal
from org_atlas.storage.base import OrgStore


def extract_bearer_token(headers: Mapping[str, str]) -> str | None:
    """Extract a bearer token case-insensitively from HTTP headers."""
    auth_header = None
    for key, value in headers.items():
        if key.lower() == "authorization":
            auth_header = value
            break
    if not auth_header:
        return None
    parts = auth_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1].strip() or None


class LocalApiKeyAuthProvider:
    """Validates SHA-256 hashed API tokens created via `org-atlas token create`."""

    name = "local"

    def __init__(self, settings: Settings, store: OrgStore) -> None:
        self.settings = settings
        self.store = store

    def authenticate(self, headers: Mapping[str, str]) -> Principal:
        raw_token = extract_bearer_token(headers)
        if not raw_token:
            if self.settings.allow_anonymous_local:
                return Principal(
                    handle=self.settings.anonymous_handle,
                    display_name=self.settings.anonymous_handle,
                    roles=["member", "admin"],
                    provider=self.name,
                )
            raise AuthenticationError("Missing Authorization: Bearer <token> header.")

        record = self.store.verify_token(raw_token)
        if not record:
            raise AuthenticationError("Invalid or revoked API token.")

        person = self.store.get_person(record.handle)
        return Principal(
            handle=record.handle,
            display_name=person.name if person else record.handle,
            email=person.email if person else None,
            roles=record.roles,
            provider=self.name,
            claims={"token_id": record.id, "token_label": record.label},
        )
