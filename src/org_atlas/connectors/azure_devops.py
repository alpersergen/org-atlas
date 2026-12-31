"""Azure DevOps connector: infers ownership from CODEOWNERS, pull requests, and work items.

Signals (all ``inferred``):
  - CODEOWNERS owners of ``*`` -> ``owns`` repo; owners of other paths -> ``maintains`` repo
  - Completed PR authors -> ``maintains`` repo; approving reviewers -> ``reviews`` repo
  - Assignees of recently changed work items -> ``knows`` the area path

Authenticates with ``ORG_ATLAS_AZURE_DEVOPS_PAT`` (Code: Read, Work Items: Read, Project: Read)
or ``DefaultAzureCredential`` (the identity must be added as a user in the organization).
"""

from __future__ import annotations

import base64
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from urllib.parse import quote

import httpx

from org_atlas.config import Settings
from org_atlas.connectors._common import IdentityResolver, parse_codeowners, request_with_retry
from org_atlas.connectors.base import OwnershipRecord, PersonRecord
from org_atlas.models import RelationType, SubjectType, utc_now

_ADO_SCOPE = "499b84ac-1321-427f-aa17-267ca6975798/.default"
_API = "api-version=7.1"
_CODEOWNERS_PATHS = ("/CODEOWNERS", "/.azuredevops/CODEOWNERS", "/.github/CODEOWNERS", "/docs/CODEOWNERS")
_APPROVING_VOTES = (5, 10)
_WORK_ITEM_BATCH = 200


class AzureDevOpsConnector:
    name = "azure_devops"

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.Client | None = None,
        credential: Any = None,
    ) -> None:
        if not settings.azure_devops_org_url:
            raise ValueError("AzureDevOpsConnector requires ORG_ATLAS_AZURE_DEVOPS_ORG_URL.")
        self.settings = settings
        self.org_url = settings.azure_devops_org_url.rstrip("/")
        self._client = http_client or httpx.Client(timeout=30.0)
        self._credential = credential
        self.identities = IdentityResolver(settings.identity_map)

    @property
    def warnings(self) -> list[str]:
        return self.identities.warnings(self.name)

    # -- HTTP ---------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        pat = self.settings.azure_devops_pat
        if pat:
            headers["Authorization"] = "Basic " + base64.b64encode(f":{pat}".encode()).decode()
            return headers
        if self._credential is None:
            try:
                from azure.identity import DefaultAzureCredential
            except ImportError as exc:
                raise RuntimeError(
                    "Set ORG_ATLAS_AZURE_DEVOPS_PAT or install: pip install \"org-atlas[azure]\""
                ) from exc
            self._credential = DefaultAzureCredential()
        headers["Authorization"] = f"Bearer {self._credential.get_token(_ADO_SCOPE).token}"
        return headers

    def _get(self, url: str, params: dict[str, Any] | None = None) -> httpx.Response:
        return request_with_retry(lambda: self._client.get(url, headers=self._headers(), params=params))

    def _post(self, url: str, body: dict[str, Any]) -> httpx.Response:
        return request_with_retry(lambda: self._client.post(url, headers=self._headers(), json=body))

    def _project_url(self, project: str) -> str:
        return f"{self.org_url}/{quote(project, safe='')}/_apis"

    def _projects(self) -> list[str]:
        if self.settings.azure_devops_projects:
            return list(self.settings.azure_devops_projects)
        names: list[str] = []
        token: str | None = None
        while True:
            params = {"$top": 100}
            if token:
                params["continuationToken"] = token
            resp = self._get(f"{self.org_url}/_apis/projects?{_API}", params)
            resp.raise_for_status()
            names.extend(p["name"] for p in resp.json().get("value", []))
            token = resp.headers.get("x-ms-continuationtoken")
            if not token:
                return names

    # -- Signals ------------------------------------------------------------

    def _person(self, identity: dict[str, Any] | None) -> tuple[str | None, str | None]:
        if not identity or identity.get("isContainer"):
            return None, None
        name = identity.get("displayName")
        handle = self.identities.resolve(
            identity.get("uniqueName"), identity.get("id"), identity.get("descriptor"), label=name or ""
        )
        return handle, name

    def _codeowners(self, project: str, repo: dict[str, Any]) -> Iterator[OwnershipRecord]:
        base = f"{self._project_url(project)}/git/repositories/{repo['id']}/items"
        for path in _CODEOWNERS_PATHS:
            resp = self._get(f"{base}?{_API}", {"path": path, "includeContent": "true", "$format": "json"})
            if resp.status_code == 404:
                continue
            resp.raise_for_status()
            for pattern, owners in parse_codeowners(resp.json().get("content") or ""):
                relation = RelationType.OWNS if pattern in ("*", "/", "/*") else RelationType.MAINTAINS
                for owner in owners:
                    handle = self.identities.resolve(owner, label=owner)
                    if not handle:
                        continue
                    yield OwnershipRecord(
                        person_handle=handle,
                        subject_name=repo["name"],
                        subject_type=SubjectType.REPO,
                        relation=relation,
                        summary=f"CODEOWNERS {path} lists {owner} for {pattern}",
                        reference_ref=f"ado:{project}/{repo['name']}/codeowners/{pattern}/{handle}",
                        confidence=0.75 if relation == RelationType.OWNS else None,
                    )
            return

    def _pull_requests(self, project: str) -> Iterator[OwnershipRecord]:
        min_time = (utc_now() - timedelta(days=self.settings.azure_devops_days)).isoformat()
        skip = 0
        while skip < self.settings.azure_devops_max_items:
            resp = self._get(
                f"{self._project_url(project)}/git/pullrequests?{_API}",
                {
                    "searchCriteria.status": "completed",
                    "searchCriteria.queryTimeRangeType": "closed",
                    "searchCriteria.minTime": min_time,
                    "$top": 100,
                    "$skip": skip,
                },
            )
            resp.raise_for_status()
            prs = resp.json().get("value", [])
            for pr in prs:
                repo = (pr.get("repository") or {}).get("name")
                pr_id = pr.get("pullRequestId")
                if not repo or pr_id is None:
                    continue
                title = (pr.get("title") or "")[:160]
                handle, name = self._person(pr.get("createdBy"))
                if handle:
                    yield OwnershipRecord(
                        person_handle=handle,
                        person_name=name,
                        subject_name=repo,
                        subject_type=SubjectType.REPO,
                        relation=RelationType.MAINTAINS,
                        summary=f"Authored merged PR !{pr_id}: {title}",
                        reference_ref=f"ado:{project}/{repo}/pr/{pr_id}/author",
                    )
                for reviewer in pr.get("reviewers") or []:
                    if reviewer.get("vote") not in _APPROVING_VOTES:
                        continue
                    r_handle, r_name = self._person(reviewer)
                    if r_handle and r_handle != handle:
                        yield OwnershipRecord(
                            person_handle=r_handle,
                            person_name=r_name,
                            subject_name=repo,
                            subject_type=SubjectType.REPO,
                            relation=RelationType.REVIEWS,
                            summary=f"Approved PR !{pr_id}: {title}",
                            reference_ref=f"ado:{project}/{repo}/pr/{pr_id}/review/{r_handle}",
                        )
            if len(prs) < 100:
                return
            skip += 100

    def _work_items(self, project: str) -> Iterator[OwnershipRecord]:
        wiql = self.settings.azure_devops_wiql or (
            "SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
            f"AND [System.ChangedDate] >= @Today - {self.settings.azure_devops_days} "
            "AND [System.AssignedTo] <> '' ORDER BY [System.ChangedDate] DESC"
        )
        resp = self._post(
            f"{self._project_url(project)}/wit/wiql?{_API}&$top={self.settings.azure_devops_max_items}",
            {"query": wiql},
        )
        resp.raise_for_status()
        ids = [w["id"] for w in resp.json().get("workItems", [])][: self.settings.azure_devops_max_items]
        for start in range(0, len(ids), _WORK_ITEM_BATCH):
            batch = self._post(
                f"{self._project_url(project)}/wit/workitemsbatch?{_API}",
                {
                    "ids": ids[start : start + _WORK_ITEM_BATCH],
                    "fields": [
                        "System.Title",
                        "System.AreaPath",
                        "System.AssignedTo",
                        "System.WorkItemType",
                    ],
                },
            )
            batch.raise_for_status()
            for item in batch.json().get("value", []):
                fields = item.get("fields") or {}
                assignee = fields.get("System.AssignedTo")
                handle, name = self._person(assignee if isinstance(assignee, dict) else None)
                area = (fields.get("System.AreaPath") or project).split("\\")[-1]
                if not handle:
                    continue
                kind = fields.get("System.WorkItemType") or "Work item"
                title = (fields.get("System.Title") or "")[:160]
                yield OwnershipRecord(
                    person_handle=handle,
                    person_name=name,
                    subject_name=area,
                    subject_type=SubjectType.DOMAIN,
                    relation=RelationType.KNOWS,
                    summary=f"Assigned {kind} #{item['id']}: {title}",
                    reference_ref=f"ado:{project}/workitem/{item['id']}/{handle}",
                )

    # -- Connector protocol -------------------------------------------------

    def fetch_people(self) -> Iterator[PersonRecord]:
        return iter(())

    def fetch_ownership(self) -> Iterator[OwnershipRecord]:
        for project in self._projects():
            resp = self._get(f"{self._project_url(project)}/git/repositories?{_API}")
            resp.raise_for_status()
            for repo in resp.json().get("value", []):
                if repo.get("isDisabled"):
                    continue
                yield from self._codeowners(project, repo)
            yield from self._pull_requests(project)
            if self.settings.azure_devops_include_work_items:
                yield from self._work_items(project)
