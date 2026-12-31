"""Microsoft Graph connector: syncs the Entra ID / Microsoft 365 org chart.

Required application permission: ``User.Read.All`` (plus ``MailboxSettings.Read`` when
``ORG_ATLAS_AZURE_GRAPH_INCLUDE_TIMEZONE=true``). Authenticates with
``ORG_ATLAS_AZURE_GRAPH_ACCESS_TOKEN`` or ``DefaultAzureCredential`` (Managed Identity, az login, ...).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit

import httpx

from org_atlas.config import Settings
from org_atlas.connectors._common import request_with_retry
from org_atlas.connectors.base import OwnershipRecord, PersonRecord

_USER_FIELDS = "id,displayName,userPrincipalName,mail,jobTitle,department,accountEnabled,userType"


class MicrosoftGraphConnector:
    """Reads users, managers, and (optionally) mailbox time zones from Microsoft Graph."""

    name = "microsoft_graph"

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.Client | None = None,
        credential: Any = None,
    ) -> None:
        self.settings = settings
        self.endpoint = settings.azure_graph_endpoint.rstrip("/")
        parts = urlsplit(self.endpoint)
        self.scope = f"{parts.scheme}://{parts.netloc}/.default"
        self._client = http_client or httpx.Client(timeout=30.0)
        self._credential = credential

    def _headers(self) -> dict[str, str]:
        token = self.settings.azure_graph_access_token
        if not token:
            if self._credential is None:
                try:
                    from azure.identity import DefaultAzureCredential
                except ImportError as exc:
                    raise RuntimeError(
                        "Set ORG_ATLAS_AZURE_GRAPH_ACCESS_TOKEN or install: pip install \"org-atlas[azure]\""
                    ) from exc
                self._credential = DefaultAzureCredential()
            token = self._credential.get_token(self.scope).token
        return {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    def _get(self, url: str, params: dict[str, str] | None = None) -> httpx.Response:
        return request_with_retry(lambda: self._client.get(url, headers=self._headers(), params=params))

    def _iter_users(self) -> Iterator[dict[str, Any]]:
        url: str | None = f"{self.endpoint}/users"
        params: dict[str, str] | None = {
            "$select": _USER_FIELDS,
            "$expand": "manager($select=id,userPrincipalName)",
            "$top": str(self.settings.azure_graph_page_size),
        }
        while url:
            resp = self._get(url, params)
            resp.raise_for_status()
            payload = resp.json()
            yield from payload.get("value", [])
            url = payload.get("@odata.nextLink")
            params = None  # nextLink already carries the query

    def _mailbox_timezone(self, user_id: str) -> str | None:
        resp = self._get(f"{self.endpoint}/users/{user_id}/mailboxSettings")
        if resp.status_code in (403, 404):
            # No mailbox or no MailboxSettings.Read for this user: keep existing timezone
            return None
        resp.raise_for_status()
        data = resp.json()
        working = (data.get("workingHours") or {}).get("timeZone") or {}
        return data.get("timeZone") or working.get("name")

    def fetch_people(self) -> Iterator[PersonRecord]:
        for user in self._iter_users():
            upn = user.get("userPrincipalName")
            if not upn:
                continue
            if user.get("userType") == "Guest" and not self.settings.azure_graph_include_guests:
                continue
            manager = user.get("manager") or {}
            timezone = (
                self._mailbox_timezone(user["id"])
                if self.settings.azure_graph_include_timezone and user.get("id")
                else None
            )
            yield PersonRecord(
                handle=upn.lower(),
                name=user.get("displayName") or upn,
                email=(user.get("mail") or upn).lower(),
                role=user.get("jobTitle"),
                team=user.get("department"),
                manager_handle=(manager.get("userPrincipalName") or "").lower() or None,
                timezone=timezone,
                active=user.get("accountEnabled", True) is not False,
            )

    def fetch_ownership(self) -> Iterator[OwnershipRecord]:
        return iter(())
