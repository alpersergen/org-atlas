"""Tests for the connector sync engine, Microsoft Graph connector, and Postgres Entra auth."""

import httpx

from org_atlas.config import Settings
from org_atlas.connectors.base import OwnershipRecord, PersonRecord
from org_atlas.connectors.microsoft_graph import MicrosoftGraphConnector
from org_atlas.connectors.sync import run_sync
from org_atlas.models import RelationType, ResponsibilityStatus
from org_atlas.registry import list_providers
from org_atlas.search.store_backed import StoreBackedSearchIndex
from org_atlas.service import OrgAtlasService
from org_atlas.storage.postgres import PostgresOrgStore
from org_atlas.storage.sqlite import SQLiteOrgStore


def _service(tmp_path) -> OrgAtlasService:
    store = SQLiteOrgStore(settings=Settings(sqlite_path=tmp_path / "t.db"))
    return OrgAtlasService(store, StoreBackedSearchIndex(store=store))


class _FakeConnector:
    name = "fake"

    def __init__(self, people, ownership=()):
        self.people = people
        self.ownership = ownership

    def fetch_people(self):
        return list(self.people)

    def fetch_ownership(self):
        return list(self.ownership)


def test_sync_people_is_idempotent_and_dry_run_writes_nothing(tmp_path):
    svc = _service(tmp_path)
    people = [
        PersonRecord(handle="Maya@corp.com", name="Maya", role="VP Eng"),
        PersonRecord(handle="deniz@corp.com", name="Deniz", manager_handle="MAYA@corp.com"),
    ]

    dry = run_sync(svc, _FakeConnector(people), dry_run=True)
    assert dry.people_created == 2
    assert svc.get_person("maya@corp.com") is None

    first = run_sync(svc, _FakeConnector(people))
    assert first.people_created == 2
    assert svc.get_person("deniz@corp.com").manager_handle == "maya@corp.com"

    second = run_sync(svc, _FakeConnector(people))
    assert (second.people_created, second.people_updated, second.people_unchanged) == (0, 0, 2)

    people[0] = PersonRecord(handle="maya@corp.com", name="Maya", role="CTO")
    third = run_sync(svc, _FakeConnector(people))
    assert third.people_updated == 1
    assert svc.get_person("maya@corp.com").role == "CTO"


def test_deactivate_missing_only_touches_synced_domains(tmp_path):
    svc = _service(tmp_path)
    svc.upsert_person(handle="left@corp.com", name="Left")
    svc.upsert_person(handle="alice", name="Local Alice")
    svc.upsert_person(handle="partner@other.com", name="Partner")

    report = run_sync(
        svc,
        _FakeConnector([PersonRecord(handle="maya@corp.com", name="Maya")]),
        deactivate_missing=True,
    )
    assert report.people_deactivated == 1
    assert svc.get_person("left@corp.com").active is False
    assert svc.get_person("alice").active is True
    assert svc.get_person("partner@other.com").active is True


def test_ownership_ingested_once_and_never_overrides_verified_summary(tmp_path):
    svc = _service(tmp_path)
    resp, _ = svc.propose_responsibility(
        person_handle="deniz@corp.com",
        subject_name="billing-api",
        relation=RelationType.OWNS,
        summary="Human-confirmed owner",
        created_by="maya",
        status=ResponsibilityStatus.VERIFIED,
    )
    signal = OwnershipRecord(
        person_handle="deniz@corp.com",
        subject_name="billing-api",
        relation=RelationType.OWNS,
        summary="Reviewed PR 42",
        reference_ref="pr:42",
    )

    first = run_sync(svc, _FakeConnector([], [signal]))
    second = run_sync(svc, _FakeConnector([], [signal]))
    assert (first.ownership_proposed, second.ownership_skipped) == (1, 1)

    updated = svc.list_responsibilities(person_handle="deniz@corp.com")[0]
    assert updated.id == resp.id
    assert updated.status == ResponsibilityStatus.VERIFIED
    assert updated.summary == "Human-confirmed owner"
    assert updated.evidence_count == 2


class _FakeCredential:
    def __init__(self):
        self.scopes = []

    def get_token(self, scope):
        self.scopes.append(scope)
        return type("Tok", (), {"token": "tok-123"})()


def test_microsoft_graph_connector_pages_and_maps_users():
    page2 = "https://graph.microsoft.com/v1.0/users?$skiptoken=abc"
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.headers["Authorization"] == "Bearer tok-123"
        url = str(request.url)
        if url.endswith("/mailboxSettings"):
            if "/u2/" in url:
                return httpx.Response(404)
            return httpx.Response(200, json={"timeZone": "W. Europe Standard Time"})
        if "skiptoken" in url:
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "id": "u2",
                            "displayName": "Deniz Kaya",
                            "userPrincipalName": "Deniz@corp.com",
                            "jobTitle": "Engineer",
                            "department": "Payments",
                            "accountEnabled": False,
                            "manager": {"id": "u1", "userPrincipalName": "Maya@corp.com"},
                        },
                        {"id": "g1", "userPrincipalName": "guest#EXT#@corp.com", "userType": "Guest"},
                    ]
                },
            )
        assert "manager" in request.url.params["$expand"]
        return httpx.Response(
            200,
            json={
                "value": [
                    {
                        "id": "u1",
                        "displayName": "Maya Chen",
                        "userPrincipalName": "maya@corp.com",
                        "mail": "Maya.Chen@corp.com",
                        "jobTitle": "VP Engineering",
                        "department": "Engineering",
                        "accountEnabled": True,
                    }
                ],
                "@odata.nextLink": page2,
            },
        )

    cred = _FakeCredential()
    connector = MicrosoftGraphConnector(
        Settings(azure_graph_include_timezone=True),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        credential=cred,
    )
    people = list(connector.fetch_people())

    assert [p.handle for p in people] == ["maya@corp.com", "deniz@corp.com"]
    maya, deniz = people
    assert (maya.email, maya.role, maya.team, maya.timezone) == (
        "maya.chen@corp.com",
        "VP Engineering",
        "Engineering",
        "W. Europe Standard Time",
    )
    assert deniz.manager_handle == "maya@corp.com"
    assert deniz.active is False
    assert deniz.timezone is None
    assert set(cred.scopes) == {"https://graph.microsoft.com/.default"}
    assert "microsoft_graph" in list_providers("org_atlas.connectors")


def test_postgres_entra_auth_uses_token_and_requires_tls():
    cred = _FakeCredential()
    store = PostgresOrgStore.__new__(PostgresOrgStore)
    store.settings = Settings(postgres_use_entra_auth=True)
    store._credential = cred

    assert store._connect_kwargs() == {"password": "tok-123", "sslmode": "require"}
    assert cred.scopes == ["https://ossrdbms-aad.database.windows.net/.default"]

    store.settings = Settings(postgres_use_entra_auth=True, postgres_sslmode="verify-full")
    assert store._connect_kwargs()["sslmode"] == "verify-full"

    store.settings = Settings()
    assert store._connect_kwargs() == {}
