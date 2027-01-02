"""Focused tests for access-control holder discovery (grants_access)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from org_atlas.config import Settings
from org_atlas.connectors.azure_devops import AzureDevOpsConnector
from org_atlas.connectors.azure_entra_access import AzureEntraAccessConnector
from org_atlas.connectors.azure_rbac import AzureRbacConnector
from org_atlas.connectors.jira import JiraConnector
from org_atlas.connectors.sync import run_sync
from org_atlas.context import reset_current_principal, set_current_principal
from org_atlas.models import Principal, RelationType, SubjectType
from org_atlas.registry import load_provider_class
from org_atlas.search.aws_opensearch import AwsOpenSearchIndex
from org_atlas.search.azure_ai_search import AzureAISearchIndex
from org_atlas.search.gcp_vertex_search import GcpVertexSearchIndex
from org_atlas.search.store_backed import StoreBackedSearchIndex
from org_atlas.server.app import create_app
from org_atlas.service import OrgAtlasService
from org_atlas.storage.sqlite import SQLiteOrgStore


def _make_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_access_connector_entry_points_registered() -> None:
    assert load_provider_class("org_atlas.connectors", "azure_entra_access") is AzureEntraAccessConnector
    assert load_provider_class("org_atlas.connectors", "azure_rbac") is AzureRbacConnector


def test_sqlite_access_metadata_preservation_and_relation_filter(tmp_path: Path) -> None:
    db_path = tmp_path / "access.db"
    settings = Settings(sqlite_path=db_path, _env_file=None)
    store = SQLiteOrgStore(settings=settings, db_path=db_path)
    try:

        store.propose_responsibility(
            person_handle="sara@corp.com",
            person_name="Sara",
            subject_name="billing-prod",
            subject_type=SubjectType.SERVICE,
            relation=RelationType.GRANTS_ACCESS,
            summary="Approves production billing access",
            created_by="sync",
            access_request_url="https://myaccess.microsoft.com/billing",
            approval_group="sg-access-billing",
        )
        store.propose_responsibility(
            person_handle="alex@corp.com",
            person_name="Alex",
            subject_name="billing-prod",
            subject_type=SubjectType.SERVICE,
            relation=RelationType.MAINTAINS,
            summary="Maintains billing service code",
            created_by="sync",
        )

        # Updating subject without access metadata must preserve existing values
        subj = store.list_subjects()[0]
        assert subj.access_request_url == "https://myaccess.microsoft.com/billing"
        assert subj.approval_group == "sg-access-billing"

        all_hits = store.search_owners("billing-prod")
        assert len(all_hits) == 2

        access_hits = store.search_owners("billing-prod", relation=RelationType.GRANTS_ACCESS)
        assert len(access_hits) == 1
        assert access_hits[0].person.handle == "sara@corp.com"
        assert access_hits[0].subject.approval_group == "sg-access-billing"
        assert access_hits[0].subject.access_request_url == "https://myaccess.microsoft.com/billing"
    finally:
        store.close()


def test_rest_and_mcp_who_grants_access(tmp_path: Path) -> None:
    db_path = tmp_path / "api.db"
    settings = Settings(
        sqlite_path=db_path,
        auth_provider="local",
        allow_anonymous_local=True,
        anonymous_handle="tester",
        _env_file=None,
    )
    app = create_app(settings=settings)
    with TestClient(app) as client:
        r = client.post(
            "/api/responsibilities",
            json={
                "person_handle": "nina@corp.com",
                "person_name": "Nina",
                "subject_name": "data-warehouse",
                "subject_type": "service",
                "relation": "grants_access",
                "summary": "Warehouse access approver",
                "access_request_url": "https://myaccess.microsoft.com/dw",
                "approval_group": "sg-dw-approvers",
            },
        )
        assert r.status_code == 201
        client.post(
            "/api/responsibilities",
            json={
                "person_handle": "ben@corp.com",
                "person_name": "Ben",
                "subject_name": "data-warehouse",
                "subject_type": "service",
                "relation": "owns",
                "summary": "Warehouse technical owner",
            },
        )

        search_all = client.get("/api/search", params={"q": "data-warehouse"}).json()
        assert search_all["count"] == 2

        search_access = client.get(
            "/api/search", params={"q": "data-warehouse", "relation": "grants_access"}
        ).json()
        assert search_access["count"] == 1
        assert search_access["results"][0]["person"]["handle"] == "nina@corp.com"
        assert search_access["results"][0]["subject"]["approval_group"] == "sg-dw-approvers"
        assert search_access["results"][0]["subject"]["access_request_url"] == "https://myaccess.microsoft.com/dw"

        subjects = client.get("/api/subjects").json()["subjects"]
        dw = next(s for s in subjects if s["name"] == "data-warehouse")
        assert dw["approval_group"] == "sg-dw-approvers"
        assert dw["access_request_url"] == "https://myaccess.microsoft.com/dw"

        # Invoke registered MCP tools directly
        tools = {t.name: t.fn for t in app.state.mcp._tool_manager.list_tools()}
        assert "who_grants_access" in tools
        tok = set_current_principal(Principal(handle="tester", display_name="Tester"))
        try:
            mcp_res = tools["who_grants_access"](query="data-warehouse")
            assert mcp_res["count"] == 1
            assert mcp_res["results"][0]["person"]["handle"] == "nina@corp.com"
            assert mcp_res["results"][0]["subject"]["approval_group"] == "sg-dw-approvers"
        finally:
            reset_current_principal(tok)


def test_azure_entra_access_connector_apps_groups_and_packages(tmp_path: Path) -> None:
    user_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal user_calls
        path = request.url.path
        if path == "/v1.0/servicePrincipals":
            return httpx.Response(
                200,
                json={
                    "value": [
                        {"id": "sp1", "appId": "app-1", "displayName": "Payments Portal", "servicePrincipalType": "Application"},
                        {"id": "sp2", "appId": "app-2", "displayName": "MI Ignored", "servicePrincipalType": "ManagedIdentity"},
                    ]
                },
            )
        if path == "/v1.0/servicePrincipals/sp1/owners":
            return httpx.Response(
                200,
                json={"value": [{"@odata.type": "#microsoft.graph.user", "id": "u1", "displayName": "Ada", "userPrincipalName": "ada@corp.com"}]},
            )
        if path == "/v1.0/groups":
            return httpx.Response(
                200,
                json={
                    "value": [
                        {"id": "g1", "displayName": "sg-access-prod", "securityEnabled": True},
                        {"id": "g2", "displayName": "all-staff", "securityEnabled": True},
                        {"id": "g3", "displayName": "sg-access-m365", "securityEnabled": False},
                    ]
                },
            )
        if path == "/v1.0/groups/g1/owners":
            return httpx.Response(
                200,
                json={"value": [{"id": "u2", "displayName": "Lin", "mail": "lin@corp.com"}]},
            )
        if path == "/v1.0/identityGovernance/entitlementManagement/accessPackages":
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "id": "pkg1",
                            "displayName": "Finance Analytics",
                            "assignmentPolicies": [
                                {
                                    "id": "pol1",
                                    "requestApprovalSettings": {
                                        "stages": [
                                            {
                                                "primaryApprovers": [
                                                    {"@odata.type": "#microsoft.graph.singleUser", "userId": "u3"},
                                                    {"@odata.type": "#microsoft.graph.singleUser", "userId": "u3"},
                                                    {"@odata.type": "#microsoft.graph.groupMembers", "groupId": "g-app", "description": "Finance Approvers"},
                                                ]
                                            }
                                        ]
                                    },
                                }
                            ],
                        }
                    ]
                },
            )
        if path == "/v1.0/users/u3":
            user_calls += 1
            return httpx.Response(200, json={"id": "u3", "displayName": "Sam", "userPrincipalName": "sam@corp.com"})
        if path == "/v1.0/groups/g-app/owners":
            return httpx.Response(200, json={"value": [{"id": "u4", "displayName": "Kai", "mail": "kai@corp.com"}]})
        return httpx.Response(404)

    settings = Settings(
        azure_graph_access_token="tok",
        azure_access_group_prefixes=["sg-access-"],
        azure_access_myaccess_url="https://myaccess.microsoft.com",
        _env_file=None,
    )
    connector = AzureEntraAccessConnector(settings, http_client=_make_client(handler))
    records = list(connector.fetch_ownership())
    assert user_calls == 1
    assert {(r.subject_name, r.person_handle, r.relation, r.approval_group) for r in records} == {
        ("Payments Portal", "ada@corp.com", RelationType.GRANTS_ACCESS, None),
        ("sg-access-prod", "lin@corp.com", RelationType.GRANTS_ACCESS, "sg-access-prod"),
        ("Finance Analytics", "sam@corp.com", RelationType.GRANTS_ACCESS, None),
        ("Finance Analytics", "kai@corp.com", RelationType.GRANTS_ACCESS, "Finance Approvers"),
    }

    # Verify idempotent sync stores metadata
    db_path = tmp_path / "sync.db"
    store = SQLiteOrgStore(Settings(sqlite_path=db_path, _env_file=None), db_path=db_path)
    try:
        service = OrgAtlasService(store, StoreBackedSearchIndex(store=store))
        rep1 = run_sync(service, AzureEntraAccessConnector(settings, http_client=_make_client(handler)))
        rep2 = run_sync(service, AzureEntraAccessConnector(settings, http_client=_make_client(handler)))
        assert rep1.ownership_proposed == 4
        assert rep2.ownership_skipped == 4
    finally:
        store.close()

    # Entitlement Management 403 skips cleanly without raising
    def handler_403(request: httpx.Request) -> httpx.Response:
        if "entitlementManagement" in request.url.path:
            return httpx.Response(403)
        return httpx.Response(200, json={"value": []})

    c403 = AzureEntraAccessConnector(settings, http_client=_make_client(handler_403))
    assert list(c403.fetch_ownership()) == []


def test_azure_rbac_connector_filters_roles_and_principal_types() -> None:
    sub_id = "sub-123"
    owner_role = f"/subscriptions/{sub_id}/providers/Microsoft.Authorization/roleDefinitions/8e3af657-a8ff-443c-a75c-2fe8c4bcb635"
    uaa_role = f"/subscriptions/{sub_id}/providers/Microsoft.Authorization/roleDefinitions/18d7d88d-d35e-4fb5-a5c3-7773c20a72d9"
    contrib_role = f"/subscriptions/{sub_id}/providers/Microsoft.Authorization/roleDefinitions/b24988ac-6180-42a0-ab88-20f7382dd24c"

    graph_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal graph_calls
        path = request.url.path
        if path == f"/subscriptions/{sub_id}/providers/Microsoft.Authorization/roleAssignments":
            return httpx.Response(
                200,
                json={
                    "value": [
                        {"properties": {"principalType": "User", "principalId": "oid-mapped", "roleDefinitionId": owner_role}},
                        {"properties": {"principalType": "User", "principalId": "oid-graph", "roleDefinitionId": uaa_role}},
                        {"properties": {"principalType": "User", "principalId": "oid-contrib", "roleDefinitionId": contrib_role}},
                        {"properties": {"principalType": "ServicePrincipal", "principalId": "sp-1", "roleDefinitionId": owner_role}},
                    ]
                },
            )
        if path == f"/subscriptions/{sub_id}/resourceGroups":
            return httpx.Response(200, json={"value": [{"name": "rg-core"}]})
        if path == f"/subscriptions/{sub_id}/resourceGroups/rg-core/providers/Microsoft.Authorization/roleAssignments":
            return httpx.Response(
                200,
                json={"value": [{"properties": {"principalType": "User", "principalId": "oid-graph", "roleDefinitionId": owner_role}}]},
            )
        if path == "/v1.0/users/oid-graph":
            graph_calls += 1
            return httpx.Response(200, json={"id": "oid-graph", "displayName": "Grace", "userPrincipalName": "grace@corp.com"})
        return httpx.Response(404)

    settings = Settings(
        azure_rbac_subscription_ids=[sub_id],
        azure_rbac_access_token="arm-tok",
        azure_graph_access_token="graph-tok",
        identity_map={"oid-mapped": "owner@corp.com"},
        _env_file=None,
    )
    records = list(AzureRbacConnector(settings, http_client=_make_client(handler)).fetch_ownership())
    assert graph_calls == 1
    assert {(r.subject_name, r.person_handle, r.relation) for r in records} == {
        (f"azure:{sub_id}", "owner@corp.com", RelationType.GRANTS_ACCESS),
        (f"azure:{sub_id}", "grace@corp.com", RelationType.GRANTS_ACCESS),
        (f"azure:{sub_id}/rg-core", "grace@corp.com", RelationType.GRANTS_ACCESS),
    }


def test_ado_and_jira_opt_in_project_admins() -> None:
    def ado_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/org/_apis/projects":
            return httpx.Response(200, json={"value": [{"name": "Core"}]})
        if path == "/org/Core/_apis/git/repositories":
            return httpx.Response(200, json={"value": []})
        if path == "/org/Core/_apis/git/pullrequests":
            return httpx.Response(200, json={"value": []})
        if path == "/org/_apis/projects/Core/teams":
            return httpx.Response(200, json={"value": [{"id": "t1", "name": "Core Team"}]})
        if path == "/org/_apis/projects/Core/teams/t1/members":
            return httpx.Response(
                200,
                json={
                    "value": [
                        {"isTeamAdmin": True, "identity": {"displayName": "Admin", "uniqueName": "admin@corp.com"}},
                        {"isTeamAdmin": False, "identity": {"displayName": "Dev", "uniqueName": "dev@corp.com"}},
                    ]
                },
            )
        return httpx.Response(404)

    ado_off = Settings(
        azure_devops_org_url="https://dev.azure.com/org",
        azure_devops_pat="pat",
        azure_devops_include_work_items=False,
        _env_file=None,
    )
    assert list(AzureDevOpsConnector(ado_off, http_client=_make_client(ado_handler)).fetch_ownership()) == []

    ado_on = ado_off.model_copy(update={"azure_devops_include_project_admins": True})
    ado_recs = list(AzureDevOpsConnector(ado_on, http_client=_make_client(ado_handler)).fetch_ownership())
    assert len(ado_recs) == 1
    assert ado_recs[0].relation == RelationType.GRANTS_ACCESS
    assert ado_recs[0].person_handle == "admin@corp.com"
    assert ado_recs[0].approval_group == "Core Team"

    def jira_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/rest/api/3/project/search":
            return httpx.Response(200, json={"values": [{"key": "PAY", "name": "Payments"}], "isLast": True})
        if path == "/rest/api/3/project/PAY/components":
            return httpx.Response(200, json=[])
        if path == "/rest/api/3/search/jql":
            return httpx.Response(200, json={"issues": [], "isLast": True})
        if path == "/rest/api/3/project/PAY/role":
            return httpx.Response(
                200,
                json={"Administrators": "https://corp.atlassian.net/rest/api/3/project/PAY/role/10002"},
            )
        if path == "/rest/api/3/project/PAY/role/10002":
            return httpx.Response(
                200,
                json={
                    "actors": [
                        {
                            "type": "atlassian-user-role-actor",
                            "displayName": "Pat",
                            "actorUser": {"accountId": "acc-1", "emailAddress": "pat@corp.com"},
                        },
                        {"type": "atlassian-group-role-actor", "displayName": "jira-admins"},
                    ]
                },
            )
        return httpx.Response(404)

    jira_off = Settings(
        jira_base_url="https://corp.atlassian.net",
        jira_email="bot@corp.com",
        jira_api_token="tok",
        _env_file=None,
    )
    assert list(JiraConnector(jira_off, http_client=_make_client(jira_handler)).fetch_ownership()) == []

    jira_on = jira_off.model_copy(update={"jira_include_project_admins": True})
    jira_recs = list(JiraConnector(jira_on, http_client=_make_client(jira_handler)).fetch_ownership())
    assert len(jira_recs) == 1
    assert jira_recs[0].relation == RelationType.GRANTS_ACCESS
    assert jira_recs[0].person_handle == "pat@corp.com"
    assert jira_recs[0].approval_group == "PAY Administrators"


def test_cloud_search_relation_filters() -> None:
    azure_idx = AzureAISearchIndex(
        Settings(azure_search_endpoint="https://s.search.windows.net", azure_search_api_key="k", _env_file=None)
    )
    assert (
        azure_idx._build_filter(
            subject_type=SubjectType.SERVICE,
            relation=RelationType.GRANTS_ACCESS,
            include_stale=False,
        )
        == "subject_type eq 'service' and relation eq 'grants_access' and status ne 'stale'"
    )

    gcp_idx = GcpVertexSearchIndex(
        Settings(
            gcp_project_id="proj",
            gcp_search_datastore_id="ds",
            gcp_access_token="tok",
            _env_file=None,
        )
    )
    assert (
        gcp_idx._build_filter(
            subject_type=SubjectType.SERVICE,
            relation=RelationType.GRANTS_ACCESS,
            include_stale=False,
        )
        == 'subject_type: ANY("service") AND relation: ANY("grants_access") AND NOT status: ANY("stale")'
    )

    captured: dict[str, Any] = {}

    def os_handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"hits": {"hits": []}})

    os_idx = AwsOpenSearchIndex(
        Settings(aws_opensearch_endpoint="https://os.example.com", aws_opensearch_api_key="k", _env_file=None),
        http_client=_make_client(os_handler),
    )
    os_idx.search("billing", relation=RelationType.GRANTS_ACCESS, include_stale=False)
    assert {"term": {"relation": "grants_access"}} in captured["query"]["bool"]["filter"]


@pytest.mark.parametrize("bad_url", ["javascript:alert(1)", "data:text/html,hi"])
def test_ui_sanitizes_access_request_url_helper(bad_url: str) -> None:
    html = (Path(__file__).resolve().parents[1] / "src" / "org_atlas" / "server" / "static" / "index.html").read_text(
        encoding="utf-8"
    )
    assert "function safeHttpUrl(url)" in html
    assert "/^https?:\\/\\//i.test(raw)" in html
    assert bad_url not in html
