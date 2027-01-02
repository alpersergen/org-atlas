"""Microsoft Entra ID access-control connector.

Discovers who can grant or approve access via Microsoft Graph (all ``inferred``):
  - Enterprise App (service principal) owners -> ``grants_access`` (service)
  - Security Group owners (filtered by ``ORG_ATLAS_AZURE_ACCESS_GROUP_PREFIXES``) -> ``grants_access``
  - Entitlement Management Access Package approvers -> ``grants_access`` (skips on 403/404)

Required application permissions (read-only):
  - ``Application.Read.All`` for Enterprise App owners
  - ``Group.Read.All`` for Security Group owners
  - ``EntitlementManagement.Read.All`` for Access Package approvers (optional; skipped if 403/404)
  - ``User.Read.All`` to resolve approver user IDs to handles
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit

import httpx

from org_atlas.config import Settings
from org_atlas.connectors._common import IdentityResolver, request_with_retry
from org_atlas.connectors.base import OwnershipRecord, PersonRecord
from org_atlas.models import RelationType, SubjectType


class AzureEntraAccessConnector:
    """Reads app owners, security group owners, and access package approvers from Graph."""

    name = "azure_entra_access"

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
        self.myaccess_url = settings.azure_access_myaccess_url.strip() or None
        self._client = http_client or httpx.Client(timeout=30.0)
        self._credential = credential
        self.identities = IdentityResolver(settings.identity_map)
        self._user_cache: dict[str, dict[str, Any] | None] = {}

    @property
    def warnings(self) -> list[str]:
        return self.identities.warnings(self.name)

    def _headers(self) -> dict[str, str]:
        token = self.settings.azure_graph_access_token
        if not token:
            if self._credential is None:
                try:
                    from azure.identity import DefaultAzureCredential
                except ImportError as exc:
                    raise RuntimeError(
                        'Set ORG_ATLAS_AZURE_GRAPH_ACCESS_TOKEN or install: pip install "org-atlas[azure]"'
                    ) from exc
                self._credential = DefaultAzureCredential()
            token = self._credential.get_token(self.scope).token
        return {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    def _get(self, url: str, params: dict[str, str] | None = None) -> httpx.Response:
        return request_with_retry(lambda: self._client.get(url, headers=self._headers(), params=params))

    def _iter_pages(self, url: str, params: dict[str, str] | None = None) -> Iterator[dict[str, Any]]:
        next_url: str | None = url
        next_params = params
        while next_url:
            resp = self._get(next_url, next_params)
            if resp.status_code in (403, 404):
                return
            resp.raise_for_status()
            payload = resp.json()
            yield from payload.get("value", [])
            next_url = payload.get("@odata.nextLink")
            next_params = None  # nextLink already carries the query string

    def _resolve_user_obj(self, user: dict[str, Any]) -> tuple[str | None, str | None]:
        otype = user.get("@odata.type")
        if otype and otype != "#microsoft.graph.user":
            return None, None
        name = user.get("displayName")
        handle = self.identities.resolve(
            user.get("mail"),
            user.get("userPrincipalName"),
            user.get("id"),
            label=name or "",
        )
        return handle, name

    def _lookup_user(self, user_id: str) -> dict[str, Any] | None:
        if user_id in self._user_cache:
            return self._user_cache[user_id]
        resp = self._get(
            f"{self.endpoint}/users/{user_id}",
            {"$select": "id,displayName,userPrincipalName,mail"},
        )
        if resp.status_code in (403, 404):
            self._user_cache[user_id] = None
            return None
        resp.raise_for_status()
        data = resp.json()
        self._user_cache[user_id] = data
        return data

    def _app_owners(self) -> Iterator[OwnershipRecord]:
        for sp in self._iter_pages(
            f"{self.endpoint}/servicePrincipals",
            {"$select": "id,appId,displayName,servicePrincipalType", "$top": str(self.settings.azure_graph_page_size)},
        ):
            sp_type = sp.get("servicePrincipalType")
            if sp_type and sp_type != "Application":
                continue
            sp_id = sp.get("id")
            app_name = (sp.get("displayName") or sp.get("appId") or "").strip()
            if not sp_id or not app_name:
                continue
            for owner in self._iter_pages(
                f"{self.endpoint}/servicePrincipals/{sp_id}/owners",
                {"$select": "id,displayName,userPrincipalName,mail"},
            ):
                handle, name = self._resolve_user_obj(owner)
                if not handle:
                    continue
                yield OwnershipRecord(
                    person_handle=handle,
                    person_name=name,
                    subject_name=app_name,
                    subject_type=SubjectType.SERVICE,
                    relation=RelationType.GRANTS_ACCESS,
                    summary=f"Entra ID owner of enterprise app {app_name}",
                    reference_ref=f"entra:app/{sp.get('appId') or sp_id}/owner/{handle}",
                    confidence=0.75,
                    access_request_url=self.myaccess_url,
                )

    def _group_owners(self) -> Iterator[OwnershipRecord]:
        prefixes = tuple(p.lower() for p in self.settings.azure_access_group_prefixes)
        for group in self._iter_pages(
            f"{self.endpoint}/groups",
            {"$select": "id,displayName,securityEnabled,mail", "$top": str(self.settings.azure_graph_page_size)},
        ):
            if group.get("securityEnabled") is False:
                continue
            group_id = group.get("id")
            group_name = (group.get("displayName") or "").strip()
            if not group_id or not group_name:
                continue
            if prefixes and not group_name.lower().startswith(prefixes):
                continue
            for owner in self._iter_pages(
                f"{self.endpoint}/groups/{group_id}/owners",
                {"$select": "id,displayName,userPrincipalName,mail"},
            ):
                handle, name = self._resolve_user_obj(owner)
                if not handle:
                    continue
                yield OwnershipRecord(
                    person_handle=handle,
                    person_name=name,
                    subject_name=group_name,
                    subject_type=SubjectType.DOMAIN,
                    relation=RelationType.GRANTS_ACCESS,
                    summary=f"Entra ID owner of security group {group_name}",
                    reference_ref=f"entra:group/{group_id}/owner/{handle}",
                    confidence=0.72,
                    access_request_url=self.myaccess_url,
                    approval_group=group_name,
                )

    def _access_package_approvers(self) -> Iterator[OwnershipRecord]:
        url = f"{self.endpoint}/identityGovernance/entitlementManagement/accessPackages"
        params = {
            "$select": "id,displayName,description",
            "$expand": "assignmentPolicies($select=id,displayName,requestApprovalSettings)",
            "$top": str(self.settings.azure_graph_page_size),
        }
        for pkg in self._iter_pages(url, params):
            pkg_id = pkg.get("id")
            pkg_name = (pkg.get("displayName") or "").strip()
            if not pkg_id or not pkg_name:
                continue
            seen_refs: set[str] = set()
            for policy in pkg.get("assignmentPolicies") or []:
                approval = policy.get("requestApprovalSettings") or {}
                for stage in approval.get("stages") or []:
                    approvers = list(stage.get("primaryApprovers") or []) + list(
                        stage.get("fallbackPrimaryApprovers") or []
                    )
                    for approver in approvers:
                        odata_type = approver.get("@odata.type") or ""
                        if odata_type == "#microsoft.graph.singleUser" and approver.get("userId"):
                            user = self._lookup_user(approver["userId"])
                            if not user:
                                continue
                            handle, name = self._resolve_user_obj(user)
                            if not handle:
                                continue
                            ref = f"entra:package/{pkg_id}/approver/{handle}"
                            if ref in seen_refs:
                                continue
                            seen_refs.add(ref)
                            yield OwnershipRecord(
                                person_handle=handle,
                                person_name=name,
                                subject_name=pkg_name,
                                subject_type=SubjectType.SERVICE,
                                relation=RelationType.GRANTS_ACCESS,
                                summary=f"Approver for Entra access package {pkg_name}",
                                reference_ref=ref,
                                confidence=0.8,
                                access_request_url=self.myaccess_url,
                            )
                        elif odata_type == "#microsoft.graph.groupMembers" and approver.get("groupId"):
                            group_id = approver["groupId"]
                            group_label = (approver.get("description") or group_id).strip()
                            for owner in self._iter_pages(
                                f"{self.endpoint}/groups/{group_id}/owners",
                                {"$select": "id,displayName,userPrincipalName,mail"},
                            ):
                                handle, name = self._resolve_user_obj(owner)
                                if not handle:
                                    continue
                                ref = f"entra:package/{pkg_id}/group/{group_id}/owner/{handle}"
                                if ref in seen_refs:
                                    continue
                                seen_refs.add(ref)
                                yield OwnershipRecord(
                                    person_handle=handle,
                                    person_name=name,
                                    subject_name=pkg_name,
                                    subject_type=SubjectType.SERVICE,
                                    relation=RelationType.GRANTS_ACCESS,
                                    summary=f"Approver group owner ({group_label}) for access package {pkg_name}",
                                    reference_ref=ref,
                                    confidence=0.75,
                                    access_request_url=self.myaccess_url,
                                    approval_group=group_label,
                                )

    def fetch_people(self) -> Iterator[PersonRecord]:
        return iter(())

    def fetch_ownership(self) -> Iterator[OwnershipRecord]:
        if self.settings.azure_access_include_apps:
            yield from self._app_owners()
        if self.settings.azure_access_include_groups:
            yield from self._group_owners()
        if self.settings.azure_access_include_packages:
            yield from self._access_package_approvers()
