"""Azure RBAC access-control connector.

Reads Azure Resource Manager role assignments for ``Owner`` and
``User Access Administrator`` roles assigned to human users at subscription and
(optionally) resource-group scopes, emitting ``grants_access`` edges.

Requires ``Reader`` (or ``Authorization Reader``) on the configured
``ORG_ATLAS_AZURE_RBAC_SUBSCRIPTION_IDS``. Optional Microsoft Graph lookup
resolves user object IDs to handles when not listed in ``ORG_ATLAS_IDENTITY_MAP``.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from org_atlas.config import Settings
from org_atlas.connectors._common import IdentityResolver, request_with_retry
from org_atlas.connectors.base import OwnershipRecord, PersonRecord
from org_atlas.models import RelationType, SubjectType

_PRIVILEGED_ROLES = {
    "8e3af657-a8ff-443c-a75c-2fe8c4bcb635": "Owner",
    "18d7d88d-d35e-4fb5-a5c3-7773c20a72d9": "User Access Administrator",
}
_AUTH_API_VERSION = "2022-04-01"
_RG_API_VERSION = "2021-04-01"


class AzureRbacConnector:
    """Reads Owner and User Access Administrator role assignments from Azure ARM."""

    name = "azure_rbac"

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.Client | None = None,
        credential: Any = None,
    ) -> None:
        if not settings.azure_rbac_subscription_ids:
            raise ValueError("AzureRbacConnector requires ORG_ATLAS_AZURE_RBAC_SUBSCRIPTION_IDS.")
        self.settings = settings
        self.arm_endpoint = settings.azure_rbac_arm_endpoint.rstrip("/")
        arm_parts = urlsplit(self.arm_endpoint)
        self.arm_scope = f"{arm_parts.scheme}://{arm_parts.netloc}/.default"
        self.graph_endpoint = settings.azure_graph_endpoint.rstrip("/")
        graph_parts = urlsplit(self.graph_endpoint)
        self.graph_scope = f"{graph_parts.scheme}://{graph_parts.netloc}/.default"
        self._client = http_client or httpx.Client(timeout=30.0)
        self._credential = credential
        self.identities = IdentityResolver(settings.identity_map)
        self._user_cache: dict[str, tuple[str | None, str | None]] = {}

    @property
    def warnings(self) -> list[str]:
        return self.identities.warnings(self.name)

    def _get_credential(self) -> Any:
        if self._credential is None:
            try:
                from azure.identity import DefaultAzureCredential
            except ImportError as exc:
                raise RuntimeError(
                    'Set ORG_ATLAS_AZURE_RBAC_ACCESS_TOKEN or install: pip install "org-atlas[azure]"'
                ) from exc
            self._credential = DefaultAzureCredential()
        return self._credential

    def _arm_headers(self) -> dict[str, str]:
        token = self.settings.azure_rbac_access_token
        if not token:
            token = self._get_credential().get_token(self.arm_scope).token
        return {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    def _graph_headers(self) -> dict[str, str] | None:
        token = self.settings.azure_graph_access_token
        if not token:
            try:
                token = self._get_credential().get_token(self.graph_scope).token
            except Exception:
                return None
        return {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    def _iter_arm_pages(self, url: str, params: dict[str, str] | None = None) -> Iterator[dict[str, Any]]:
        next_url: str | None = url
        next_params = params
        while next_url:
            resp = request_with_retry(
                lambda u=next_url, p=next_params: self._client.get(u, headers=self._arm_headers(), params=p)
            )
            if resp.status_code in (403, 404):
                return
            resp.raise_for_status()
            payload = resp.json()
            yield from payload.get("value", [])
            next_url = payload.get("nextLink")
            next_params = None

    def _resolve_principal(self, principal_id: str) -> tuple[str | None, str | None]:
        if principal_id in self._user_cache:
            return self._user_cache[principal_id]

        # Check explicit identity_map before hitting Graph
        mapped = self.identities._map.get(principal_id.lower())
        if mapped:
            self._user_cache[principal_id] = (mapped, None)
            return mapped, None

        headers = self._graph_headers()
        if headers is not None:
            resp = request_with_retry(
                lambda: self._client.get(
                    f"{self.graph_endpoint}/users/{principal_id}",
                    headers=headers,
                    params={"$select": "id,displayName,userPrincipalName,mail"},
                )
            )
            if resp.status_code == 200:
                user = resp.json()
                name = user.get("displayName")
                handle = self.identities.resolve(
                    user.get("mail"),
                    user.get("userPrincipalName"),
                    principal_id,
                    label=name or principal_id,
                )
                self._user_cache[principal_id] = (handle, name)
                return handle, name

        handle = self.identities.resolve(principal_id, label=principal_id)
        self._user_cache[principal_id] = (handle, None)
        return handle, None

    def _role_assignments_at_scope(
        self,
        *,
        sub_id: str,
        scope_path: str,
        subject_name: str,
        scope_ref: str,
        portal_url: str,
    ) -> Iterator[OwnershipRecord]:
        url = f"{self.arm_endpoint}{scope_path}/providers/Microsoft.Authorization/roleAssignments"
        params = {"api-version": _AUTH_API_VERSION, "$filter": "atScope()"}
        for assignment in self._iter_arm_pages(url, params):
            props = assignment.get("properties") or {}
            if props.get("principalType") != "User":
                continue
            role_def_id = str(props.get("roleDefinitionId") or "").rstrip("/")
            role_guid = role_def_id.rsplit("/", 1)[-1].lower()
            role_name = _PRIVILEGED_ROLES.get(role_guid)
            if not role_name:
                continue
            principal_id = str(props.get("principalId") or "").strip()
            if not principal_id:
                continue
            handle, name = self._resolve_principal(principal_id)
            if not handle:
                continue
            role_key = role_name.lower().replace(" ", "_")
            yield OwnershipRecord(
                person_handle=handle,
                person_name=name,
                subject_name=subject_name,
                subject_type=SubjectType.SERVICE,
                relation=RelationType.GRANTS_ACCESS,
                summary=f"Azure RBAC {role_name} on {subject_name}",
                reference_ref=f"azure_rbac:{sub_id}/{scope_ref}/{role_key}/{principal_id}",
                confidence=0.85,
                access_request_url=portal_url,
            )

    def fetch_people(self) -> Iterator[PersonRecord]:
        return iter(())

    def fetch_ownership(self) -> Iterator[OwnershipRecord]:
        for raw_sub_id in self.settings.azure_rbac_subscription_ids:
            sub_id = raw_sub_id.strip()
            if not sub_id:
                continue
            yield from self._role_assignments_at_scope(
                sub_id=sub_id,
                scope_path=f"/subscriptions/{sub_id}",
                subject_name=f"azure:{sub_id}",
                scope_ref="sub",
                portal_url=f"https://portal.azure.com/#@/resource/subscriptions/{sub_id}",
            )
            if not self.settings.azure_rbac_include_resource_groups:
                continue
            rg_url = f"{self.arm_endpoint}/subscriptions/{sub_id}/resourceGroups"
            for rg in self._iter_arm_pages(rg_url, {"api-version": _RG_API_VERSION}):
                rg_name = (rg.get("name") or "").strip()
                if not rg_name:
                    continue
                encoded_rg = quote(rg_name, safe="")
                yield from self._role_assignments_at_scope(
                    sub_id=sub_id,
                    scope_path=f"/subscriptions/{sub_id}/resourceGroups/{encoded_rg}",
                    subject_name=f"azure:{sub_id}/{rg_name}",
                    scope_ref=f"rg/{rg_name}",
                    portal_url=(
                        f"https://portal.azure.com/#@/resource/subscriptions/{sub_id}"
                        f"/resourceGroups/{encoded_rg}"
                    ),
                )
