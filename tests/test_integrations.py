"""Tests for the Azure DevOps and Jira connectors, Azure AI Search vectorizer, and telemetry."""

import json

import httpx
import pytest

from org_atlas.config import Settings
from org_atlas.connectors._common import IdentityResolver, parse_codeowners
from org_atlas.connectors.azure_devops import AzureDevOpsConnector
from org_atlas.connectors.jira import JiraConnector
from org_atlas.connectors.sync import run_sync
from org_atlas.models import RelationType
from org_atlas.search.azure_ai_search import AzureAISearchIndex
from org_atlas.search.store_backed import StoreBackedSearchIndex
from org_atlas.service import OrgAtlasService
from org_atlas.storage.sqlite import SQLiteOrgStore


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_list_settings_accept_csv_or_json(monkeypatch):
    monkeypatch.setenv("ORG_ATLAS_ALLOWED_HOSTS", "a.example.com, b.example.com")
    monkeypatch.setenv("ORG_ATLAS_JIRA_PROJECTS", '["PAY", "OPS"]')
    monkeypatch.setenv("ORG_ATLAS_AZURE_DEVOPS_PROJECTS", "")
    settings = Settings(_env_file=None)
    assert settings.allowed_hosts == ["a.example.com", "b.example.com"]
    assert settings.jira_projects == ["PAY", "OPS"]
    assert settings.azure_devops_projects == []


def test_identity_resolver_and_codeowners():
    resolver = IdentityResolver({"acc-1": "Deniz@corp.com"})
    assert resolver.resolve(None, "acc-1") == "deniz@corp.com"
    assert resolver.resolve("Maya@Corp.com") == "maya@corp.com"
    assert resolver.resolve("@alice", label="@alice") is None
    assert resolver.warnings("x") == ["x: no email/identity_map entry for '@alice' (id @alice)"]
    assert parse_codeowners("# c\n*  a@corp.com @team\n/docs/ b@corp.com # tail\n") == [
        ("*", ["a@corp.com", "@team"]),
        ("/docs/", ["b@corp.com"]),
    ]


def test_azure_devops_connector_signals_are_idempotent(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"].startswith("Basic ")
        path = request.url.path
        if path.endswith("/git/repositories"):
            return httpx.Response(200, json={"value": [{"id": "r1", "name": "billing-api"}]})
        if path.endswith("/items"):
            if request.url.params["path"] != "/.azuredevops/CODEOWNERS":
                return httpx.Response(404)
            return httpx.Response(200, json={"content": "* maya@corp.com\n/src/ deniz@corp.com\n"})
        if path.endswith("/pullrequests"):
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "pullRequestId": 7,
                            "title": "Retry webhooks",
                            "repository": {"name": "billing-api"},
                            "createdBy": {"uniqueName": "deniz@corp.com", "displayName": "Deniz"},
                            "reviewers": [
                                {"uniqueName": "maya@corp.com", "displayName": "Maya", "vote": 10},
                                {"uniqueName": "sam@corp.com", "vote": -5},
                                {"uniqueName": "[Payments]\\Team", "vote": 10, "isContainer": True},
                            ],
                        }
                    ]
                },
            )
        if path.endswith("/wit/wiql"):
            return httpx.Response(200, json={"workItems": [{"id": 42}]})
        if path.endswith("/wit/workitemsbatch"):
            assert json.loads(request.content)["ids"] == [42]
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "id": 42,
                            "fields": {
                                "System.Title": "DLQ replay",
                                "System.AreaPath": "Contoso\\Payments",
                                "System.WorkItemType": "Bug",
                                "System.AssignedTo": {"uniqueName": "CONTOSO\\olduser", "displayName": "Old"},
                            },
                        }
                    ]
                },
            )
        raise AssertionError(f"unexpected {request.method} {request.url}")

    settings = Settings(
        azure_devops_org_url="https://dev.azure.com/contoso",
        azure_devops_pat="pat",
        azure_devops_projects=["Payments"],
    )
    connector = AzureDevOpsConnector(settings, http_client=_client(handler))
    records = list(connector.fetch_ownership())
    signals = {(r.person_handle, r.relation, r.subject_name) for r in records}
    assert signals == {
        ("maya@corp.com", RelationType.OWNS, "billing-api"),
        ("deniz@corp.com", RelationType.MAINTAINS, "billing-api"),
        ("maya@corp.com", RelationType.REVIEWS, "billing-api"),
    }
    assert any("olduser" in w for w in connector.warnings)

    store = SQLiteOrgStore(settings=Settings(sqlite_path=tmp_path / "t.db"))
    svc = OrgAtlasService(store, StoreBackedSearchIndex(store=store))
    first = run_sync(svc, AzureDevOpsConnector(settings, http_client=_client(handler)))
    second = run_sync(svc, AzureDevOpsConnector(settings, http_client=_client(handler)))
    assert first.ownership_proposed == 4  # CODEOWNERS owns + maintains, PR author, PR reviewer
    assert (second.ownership_proposed, second.ownership_skipped) == (0, 4)
    assert first.warnings


@pytest.mark.parametrize("cloud", [True, False])
def test_jira_connector_cloud_and_data_center(cloud):
    lead = {"displayName": "Maya", "accountId": "acc-maya"} if cloud else {
        "displayName": "Maya",
        "name": "maya",
        "emailAddress": "maya@corp.com",
    }
    issue = {
        "key": "PAY-1",
        "fields": {
            "summary": "Webhook retries",
            "issuetype": {"name": "Bug"},
            "project": {"key": "PAY", "name": "Payments"},
            "components": [{"name": "Webhooks"}],
            "assignee": {"displayName": "Deniz", "emailAddress": "deniz@corp.com"},
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        version = "3" if cloud else "2"
        assert request.url.path.startswith(f"/rest/api/{version}/")
        auth = request.headers["Authorization"]
        assert auth.startswith("Basic ") if cloud else auth == "Bearer pat"
        path = request.url.path.split(f"/rest/api/{version}")[1]
        if path == "/project/search":
            return httpx.Response(200, json={"values": [{"key": "PAY", "name": "Payments", "lead": lead}], "isLast": True})
        if path == "/project":
            return httpx.Response(200, json=[{"key": "PAY", "name": "Payments", "lead": lead}])
        if path == "/project/PAY/components":
            return httpx.Response(200, json=[{"id": "10", "name": "Webhooks", "lead": lead}])
        if path == "/search/jql":
            assert request.url.params["jql"].startswith('project in ("PAY") AND (')
            return httpx.Response(200, json={"issues": [issue], "isLast": True})
        if path == "/search":
            return httpx.Response(200, json={"issues": [issue], "total": 1})
        raise AssertionError(f"unexpected {request.url}")

    if cloud:
        settings = Settings(
            jira_base_url="https://corp.atlassian.net",
            jira_email="bot@corp.com",
            jira_api_token="tok",
            jira_projects=["PAY"],
            identity_map={"acc-maya": "maya@corp.com"},
        )
    else:
        settings = Settings(
            jira_base_url="https://jira.corp.com",
            jira_bearer_token="pat",
            jira_api_version="2",
            jira_projects=["PAY"],
        )
    records = list(JiraConnector(settings, http_client=_client(handler)).fetch_ownership())
    assert {(r.person_handle, r.relation, r.subject_name) for r in records} == {
        ("maya@corp.com", RelationType.OWNS, "Payments"),
        ("maya@corp.com", RelationType.MAINTAINS, "Webhooks"),
        ("deniz@corp.com", RelationType.KNOWS, "Webhooks"),
    }


def test_jira_requires_credentials():
    with pytest.raises(ValueError):
        JiraConnector(Settings(jira_base_url="https://corp.atlassian.net"))


def test_azure_search_integrated_vectorizer_and_semantic_fallback():
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if body.get("queryType") == "semantic":
            return httpx.Response(400, json={"error": {"message": "semantic search not enabled"}})
        return httpx.Response(200, json={"value": []})

    settings = Settings(
        azure_search_endpoint="https://s.search.windows.net",
        azure_search_integrated_vectorization=True,
        embedding_provider="azure_openai",
        azure_openai_endpoint="https://aoai.openai.azure.com/",
        azure_openai_embedding_deployment="emb",
    )
    index = AzureAISearchIndex(settings, http_client=_client(handler))
    index.api_key = "k"

    vs = index.build_index_schema()["vectorSearch"]
    assert vs["profiles"][0]["vectorizer"] == "org-atlas-vectorizer"
    params = vs["vectorizers"][0]["azureOpenAIParameters"]
    assert params == {
        "resourceUri": "https://aoai.openai.azure.com",
        "deploymentId": "emb",
        "modelName": "text-embedding-3-small",
    }

    assert index.search("webhooks") == []
    assert len(bodies) == 2
    assert bodies[1]["vectorQueries"] == [
        {"kind": "text", "text": "webhooks", "fields": "summary_vector", "k": 10}
    ]
    assert "queryType" not in bodies[1]

    with pytest.raises(ValueError):
        AzureAISearchIndex(
            Settings(azure_search_endpoint="https://s", azure_search_integrated_vectorization=True)
        )


def test_telemetry_records_tool_latency_auth_failures_and_index_errors():
    from opentelemetry import metrics
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    from org_atlas import telemetry

    reader = InMemoryMetricReader()
    metrics.set_meter_provider(MeterProvider(metric_readers=[reader]))
    telemetry._instrument.cache_clear()

    @telemetry.instrument_tool
    def who_owns(query: str) -> str:
        """Doc."""
        return query

    assert who_owns("x") == "x"
    assert who_owns.__doc__ == "Doc." and who_owns.__wrapped__.__name__ == "who_owns"
    telemetry.record_auth_failure("local", "invalid")
    telemetry.record_index_error("azure_ai_search", "index_document")

    names = {
        m.name: m
        for rm in reader.get_metrics_data().resource_metrics
        for sm in rm.scope_metrics
        for m in sm.metrics
    }
    assert {"org_atlas.mcp.tool.duration", "org_atlas.auth.failures", "org_atlas.search.sync_errors"} <= set(names)
    point = names["org_atlas.mcp.tool.duration"].data.data_points[0]
    assert dict(point.attributes) == {"tool": "who_owns", "outcome": "ok"}
