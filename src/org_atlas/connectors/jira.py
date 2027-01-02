"""Jira connector (Jira Cloud REST v3 and Jira Data Center / Server REST v2).

Signals (all ``inferred``):
  - Project lead -> ``owns`` the project
  - Component lead -> ``maintains`` the component
  - Assignees of issues matching ``ORG_ATLAS_JIRA_JQL`` -> ``knows`` each component
    (or the project when the issue has no component)

Jira Cloud often hides ``emailAddress``; map account IDs with ``ORG_ATLAS_IDENTITY_MAP``.
"""

from __future__ import annotations

import base64
from collections.abc import Iterator
from typing import Any

import httpx

from org_atlas.config import Settings
from org_atlas.connectors._common import IdentityResolver, request_with_retry
from org_atlas.connectors.base import OwnershipRecord, PersonRecord
from org_atlas.models import RelationType, SubjectType

_ISSUE_FIELDS = "assignee,components,project,summary,issuetype"


class JiraConnector:
    name = "jira"

    def __init__(self, settings: Settings, *, http_client: httpx.Client | None = None) -> None:
        if not settings.jira_base_url:
            raise ValueError("JiraConnector requires ORG_ATLAS_JIRA_BASE_URL.")
        if not settings.jira_bearer_token and not (settings.jira_email and settings.jira_api_token):
            raise ValueError(
                "JiraConnector requires ORG_ATLAS_JIRA_EMAIL + ORG_ATLAS_JIRA_API_TOKEN (Cloud) "
                "or ORG_ATLAS_JIRA_BEARER_TOKEN (Data Center/Server PAT)."
            )
        self.settings = settings
        self.base = settings.jira_base_url.rstrip("/")
        self.version = settings.jira_api_version
        self.is_cloud = self.version == "3"
        self._client = http_client or httpx.Client(timeout=30.0)
        self.identities = IdentityResolver(settings.identity_map)

    @property
    def warnings(self) -> list[str]:
        return self.identities.warnings(self.name)

    def _headers(self) -> dict[str, str]:
        if self.settings.jira_bearer_token:
            auth = f"Bearer {self.settings.jira_bearer_token}"
        else:
            raw = f"{self.settings.jira_email}:{self.settings.jira_api_token}".encode()
            auth = "Basic " + base64.b64encode(raw).decode()
        return {"Authorization": auth, "Accept": "application/json"}

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        url = f"{self.base}/rest/api/{self.version}{path}"
        resp = request_with_retry(lambda: self._client.get(url, headers=self._headers(), params=params))
        resp.raise_for_status()
        return resp.json()

    def _person(self, user: dict[str, Any] | None) -> tuple[str | None, str | None]:
        if not user:
            return None, None
        name = user.get("displayName")
        handle = self.identities.resolve(
            user.get("emailAddress"),
            user.get("accountId"),
            user.get("name"),
            user.get("key"),
            label=name or "",
        )
        return handle, name

    def _projects(self) -> Iterator[dict[str, Any]]:
        wanted = {k.upper() for k in self.settings.jira_projects}
        if self.is_cloud:
            start = 0
            while True:
                page = self._get(
                    "/project/search",
                    {"expand": "lead", "startAt": start, "maxResults": self.settings.jira_max_results},
                )
                values = page.get("values", [])
                start += len(values)
                yield from (p for p in values if not wanted or p["key"].upper() in wanted)
                if page.get("isLast", True) or not values:
                    return
        else:
            for p in self._get("/project", {"expand": "lead"}):
                if not wanted or p["key"].upper() in wanted:
                    yield p

    def _issues(self) -> Iterator[dict[str, Any]]:
        jql = self.settings.jira_jql
        if self.settings.jira_projects:
            keys = ", ".join(f'"{k}"' for k in self.settings.jira_projects)
            order = ""
            if " order by " in jql.lower():
                idx = jql.lower().index(" order by ")
                jql, order = jql[:idx], jql[idx:]
            jql = f"project in ({keys}) AND ({jql}){order}"
        fetched = 0
        page_size = self.settings.jira_max_results
        token: str | None = None
        while fetched < self.settings.jira_max_issues:
            if self.is_cloud:
                params: dict[str, Any] = {"jql": jql, "fields": _ISSUE_FIELDS, "maxResults": page_size}
                if token:
                    params["nextPageToken"] = token
                page = self._get("/search/jql", params)
            else:
                page = self._get(
                    "/search",
                    {"jql": jql, "fields": _ISSUE_FIELDS, "maxResults": page_size, "startAt": fetched},
                )
            issues = page.get("issues", [])
            for issue in issues[: self.settings.jira_max_issues - fetched]:
                yield issue
            fetched += len(issues)
            if self.is_cloud:
                token = page.get("nextPageToken")
                if not token or page.get("isLast"):
                    return
            elif not issues or fetched >= int(page.get("total", 0)):
                return

    def _project_admins(self, project_key: str, project_name: str) -> Iterator[OwnershipRecord]:
        roles_url = f"{self.base}/rest/api/{self.version}/project/{project_key}/role"
        resp = request_with_retry(lambda: self._client.get(roles_url, headers=self._headers()))
        if resp.status_code in (403, 404):
            return
        resp.raise_for_status()
        roles = resp.json()
        admin_url = next(
            (url for role_name, url in roles.items() if role_name.lower() == "administrators"),
            None,
        )
        if not admin_url:
            return
        role_resp = request_with_retry(lambda: self._client.get(admin_url, headers=self._headers()))
        if role_resp.status_code in (403, 404):
            return
        role_resp.raise_for_status()
        access_url = (
            f"{self.base}/jira/settings/projects"
            if self.is_cloud
            else f"{self.base}/plugins/servlet/project-config/{project_key}/roles"
        )
        for actor in role_resp.json().get("actors") or []:
            if actor.get("type") != "atlassian-user-role-actor":
                continue
            actor_user = actor.get("actorUser") or {}
            name = actor.get("displayName") or actor_user.get("displayName")
            handle = self.identities.resolve(
                actor_user.get("emailAddress"),
                actor.get("emailAddress"),
                actor_user.get("accountId"),
                actor.get("name"),
                actor_user.get("name"),
                actor_user.get("key"),
                label=name or "",
            )
            if not handle:
                continue
            yield OwnershipRecord(
                person_handle=handle,
                person_name=name,
                subject_name=project_name,
                subject_type=SubjectType.DOMAIN,
                relation=RelationType.GRANTS_ACCESS,
                summary=f"Jira project administrator for {project_key}",
                reference_ref=f"jira:project/{project_key}/admin/{handle}",
                confidence=0.75,
                access_request_url=access_url,
                approval_group=f"{project_key} Administrators",
            )

    def fetch_people(self) -> Iterator[PersonRecord]:
        return iter(())

    def fetch_ownership(self) -> Iterator[OwnershipRecord]:
        for project in self._projects():
            key, pname = project["key"], project.get("name") or project["key"]
            handle, name = self._person(project.get("lead"))
            if handle:
                yield OwnershipRecord(
                    person_handle=handle,
                    person_name=name,
                    subject_name=pname,
                    subject_type=SubjectType.DOMAIN,
                    relation=RelationType.OWNS,
                    summary=f"Jira project lead for {key}",
                    reference_ref=f"jira:project/{key}/lead/{handle}",
                    confidence=0.7,
                )
            for comp in self._get(f"/project/{key}/components"):
                c_handle, c_name = self._person(comp.get("lead"))
                if c_handle:
                    yield OwnershipRecord(
                        person_handle=c_handle,
                        person_name=c_name,
                        subject_name=comp["name"],
                        subject_type=SubjectType.DOMAIN,
                        relation=RelationType.MAINTAINS,
                        summary=f"Jira component lead for {comp['name']} ({key})",
                        reference_ref=f"jira:component/{comp.get('id', comp['name'])}/lead/{c_handle}",
                        confidence=0.7,
                    )
            if self.settings.jira_include_project_admins:
                yield from self._project_admins(key, pname)

        for issue in self._issues():
            fields = issue.get("fields") or {}
            handle, name = self._person(fields.get("assignee"))
            if not handle:
                continue
            subjects = [c["name"] for c in fields.get("components") or [] if c.get("name")]
            if not subjects:
                project = fields.get("project") or {}
                subjects = [project.get("name") or project.get("key") or issue["key"].split("-")[0]]
            kind = (fields.get("issuetype") or {}).get("name") or "Issue"
            title = (fields.get("summary") or "")[:160]
            for subject in subjects:
                yield OwnershipRecord(
                    person_handle=handle,
                    person_name=name,
                    subject_name=subject,
                    subject_type=SubjectType.DOMAIN,
                    relation=RelationType.KNOWS,
                    summary=f"Assigned {kind} {issue['key']}: {title}",
                    reference_ref=f"jira:issue/{issue['key']}/{subject}/{handle}",
                )
