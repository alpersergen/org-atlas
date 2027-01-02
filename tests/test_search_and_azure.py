"""Tests for pluggable SearchIndex, Azure providers, and OrgAtlasService sync."""

import json

import httpx

from org_atlas.auth.oidc import AzureEntraAuthProvider
from org_atlas.config import Settings
from org_atlas.embeddings.azure_openai import AzureOpenAIEmbeddingProvider
from org_atlas.embeddings.local import LocalHashEmbeddingProvider
from org_atlas.models import RelationType, SearchHit, SubjectType
from org_atlas.registry import list_providers
from org_atlas.search.azure_ai_search import AzureAISearchIndex
from org_atlas.search.base import SearchDocument
from org_atlas.seed import seed_demo_data
from org_atlas.service import OrgAtlasService
from org_atlas.storage.sqlite import SQLiteOrgStore


def test_new_entry_points_registered():
    assert "azure_entra" in list_providers("org_atlas.auth")
    assert "store" in list_providers("org_atlas.search")
    assert "azure_ai_search" in list_providers("org_atlas.search")
    assert "azure_openai" in list_providers("org_atlas.embeddings")


def test_azure_entra_derives_oidc_endpoints():
    cfg = Settings(
        azure_tenant_id="11111111-2222-3333-4444-555555555555",
        azure_client_id="api://org-atlas",
    )
    provider = AzureEntraAuthProvider(cfg)
    assert provider.settings.oidc_issuer == (
        "https://login.microsoftonline.com/11111111-2222-3333-4444-555555555555/v2.0"
    )
    assert provider.settings.oidc_jwks_url == (
        "https://login.microsoftonline.com/11111111-2222-3333-4444-555555555555/discovery/v2.0/keys"
    )
    assert provider.settings.oidc_audience == "api://org-atlas"


def test_azure_entra_honors_custom_login_host():
    cfg = Settings(
        azure_tenant_id="11111111-2222-3333-4444-555555555555",
        azure_client_id="api://org-atlas",
        azure_login_host="https://login.microsoftonline.us/",
    )
    provider = AzureEntraAuthProvider(cfg)
    assert provider.settings.oidc_issuer == (
        "https://login.microsoftonline.us/11111111-2222-3333-4444-555555555555/v2.0"
    )
    assert provider.settings.oidc_jwks_url == (
        "https://login.microsoftonline.us/11111111-2222-3333-4444-555555555555/discovery/v2.0/keys"
    )


def test_azure_openai_embeddings_rest():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["api_key"] = request.headers.get("api-key")
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "embedding": [0.2, 0.3]},
                    {"index": 0, "embedding": [0.9, 0.1]},
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    cfg = Settings(
        azure_openai_endpoint="https://example.openai.azure.com",
        azure_openai_embedding_deployment="text-embedding-3-small",
        azure_openai_api_key="test-key",
        embedding_dimensions=2,
    )
    provider = AzureOpenAIEmbeddingProvider(cfg, http_client=client)
    vectors = provider.embed_batch(["first", "second"])

    assert vectors == [[0.9, 0.1], [0.2, 0.3]]
    assert captured["api_key"] == "test-key"
    assert "/deployments/text-embedding-3-small/embeddings" in captured["url"]
    assert captured["body"]["dimensions"] == 2


def test_azure_openai_settings_v1_no_dimensions_batching_and_retries():
    calls: list[tuple[str, dict]] = []
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append((str(request.url), body))
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": i, "embedding": [float(len(t)), float(i)]}
                    for i, t in enumerate(body["input"])
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    cfg = Settings(
        azure_openai_endpoint="https://example.openai.azure.com/",
        azure_openai_embedding_deployment="text-embedding-ada-002",
        azure_openai_api_key="test-key",
        azure_openai_send_dimensions=False,
        azure_openai_use_v1_endpoint=True,
        azure_openai_batch_size=2,
        azure_openai_max_retries=2,
        embedding_dimensions=1536,
    )
    provider = AzureOpenAIEmbeddingProvider(cfg, http_client=client)
    vectors = provider.embed_batch(["a", "bb", "ccc", "dddd", "eeeee"])

    # 5 inputs with batch_size=2 -> 3 batches, plus 1 retry on the first batch
    assert len(calls) == 4
    assert vectors == [[1.0, 0.0], [2.0, 1.0], [3.0, 0.0], [4.0, 1.0], [5.0, 0.0]]
    for url, body in calls:
        assert url == "https://example.openai.azure.com/openai/v1/embeddings"
        assert body["model"] == "text-embedding-ada-002"
        assert "dimensions" not in body


def test_azure_ai_search_schema_index_and_semantic_query(tmp_path):
    calls: list[tuple[str, str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        calls.append((request.method, str(request.url), body))
        if "/docs/search" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "id": "res_123",
                            "@search.score": 4.2,
                            "@search.rerankerScore": 3.4,
                            "person_id": "per_1",
                            "person_handle": "deniz",
                            "person_name": "Deniz Kaya",
                            "person_role": "Senior Backend Engineer",
                            "person_team": "Payments",
                            "subject_id": "sub_1",
                            "subject_slug": "billing-webhooks",
                            "subject_name": "billing-webhooks",
                            "subject_type": "service",
                            "subject_aliases": ["payments webhooks"],
                            "subject_description": "Stripe webhook retries",
                            "relation": "owns",
                            "status": "verified",
                            "confidence": 0.95,
                            "summary": "Owns webhook retry backoff and DLQ replay.",
                            "evidence_count": 3,
                            "updated_at": "2026-12-20T10:00:00+00:00",
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"value": []})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    cfg = Settings(
        sqlite_path=tmp_path / "az.db",
        azure_search_endpoint="https://my-search.search.windows.net",
        azure_search_index_name="org-atlas-test",
        azure_search_api_key="search-key",
        embedding_dimensions=8,
    )
    embedder = LocalHashEmbeddingProvider(dimensions=8)
    store = SQLiteOrgStore(settings=cfg, embedder=embedder)
    index = AzureAISearchIndex(cfg, store=store, embedder=embedder, http_client=client)

    index.ensure_index()
    assert calls[0][0] == "PUT"
    assert "/indexes/org-atlas-test" in calls[0][1]
    assert "semantic" in calls[0][2]
    assert calls[0][2]["fields"][-1]["dimensions"] == 8

    doc = SearchDocument(
        id="res_123",
        person_id="per_1",
        person_handle="deniz",
        person_name="Deniz Kaya",
        subject_id="sub_1",
        subject_slug="billing-webhooks",
        subject_name="billing-webhooks",
        subject_type=SubjectType.SERVICE,
        relation=RelationType.OWNS,
        status="verified",
        confidence=0.95,
        summary="Owns webhook retry backoff.",
        updated_at="2026-12-20T10:00:00+00:00",
    )
    index.index_document(doc)
    assert calls[1][2]["value"][0]["@search.action"] == "mergeOrUpload"
    assert len(calls[1][2]["value"][0]["summary_vector"]) == 8

    hits = index.search(
        "webhook retries",
        limit=5,
        subject_type=SubjectType.SERVICE,
        include_stale=False,
    )
    assert len(hits) == 1
    assert hits[0].person.handle == "deniz"
    assert hits[0].semantic_score == 3.4
    search_body = calls[2][2]
    assert search_body["queryType"] == "semantic"
    assert search_body["filter"] == "subject_type eq 'service' and status ne 'stale'"
    assert len(search_body["vectorQueries"][0]["vector"]) == 8

    index.delete_document("res_123")
    assert calls[3][2]["value"][0]["@search.action"] == "delete"
    store.close()


def test_service_syncs_writes_and_reindexes_external_index(tmp_path):
    class RecordingIndex:
        name = "recording"

        def __init__(self) -> None:
            self.ensured = False
            self.docs: dict[str, SearchDocument] = {}

        def ensure_index(self) -> None:
            self.ensured = True

        def index_document(self, doc: SearchDocument) -> None:
            self.docs[doc.id] = doc

        def delete_document(self, document_id: str) -> None:
            self.docs.pop(document_id, None)

        def search(self, query, *, limit=10, subject_type=None, include_stale=True) -> list[SearchHit]:
            return []

    cfg = Settings(sqlite_path=tmp_path / "sync.db")
    store = SQLiteOrgStore(settings=cfg)
    seed_demo_data(store)
    rec = RecordingIndex()
    svc = OrgAtlasService(store, rec)

    count = svc.reindex_all()
    assert rec.ensured is True
    assert count == 4
    assert len(rec.docs) == 4

    resp, _ = svc.propose_responsibility(
        person_handle="alex",
        subject_name="observability-stack",
        relation=RelationType.OWNS,
        summary="Owns OpenTelemetry collectors and Grafana dashboards.",
        created_by="alex",
    )
    assert resp.id in rec.docs
    assert rec.docs[resp.id].status.value == "inferred"

    svc.confirm_responsibility(responsibility_id=resp.id, confirmed_by="maya")
    assert rec.docs[resp.id].status.value == "verified"

    svc.flag_stale(responsibility_id=resp.id, flagged_by="maya", reason="Handed off")
    assert rec.docs[resp.id].status.value == "stale"
    store.close()


def test_external_search_provider_skips_store_embedding(tmp_path):
    from org_atlas.storage.azure_sql import AzureSqlOrgStore
    from org_atlas.storage.postgres import PostgresOrgStore

    class CountingEmbedder:
        name = "counting"
        dimensions = 8

        def __init__(self) -> None:
            self.calls = 0

        def embed(self, text: str) -> list[float]:
            self.calls += 1
            return [0.1] * self.dimensions

        def embed_batch(self, texts: list[str]) -> list[list[float]]:
            return [self.embed(t) for t in texts]

    # 1. SQLite + Azure AI Search: embedder is called once (search index only), SQL stores NULL
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"value": []})

    embedder = CountingEmbedder()
    cfg = Settings(
        sqlite_path=tmp_path / "ext.db",
        search_provider="azure_ai_search",
        azure_search_endpoint="https://my-search.search.windows.net",
        azure_search_api_key="search-key",
        embedding_dimensions=8,
        _env_file=None,
    )
    store = SQLiteOrgStore(settings=cfg, embedder=embedder)
    index = AzureAISearchIndex(
        cfg,
        store=store,
        embedder=embedder,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    svc = OrgAtlasService(store, index)
    resp, _ = svc.propose_responsibility(
        person_handle="alex",
        subject_name="billing-api",
        summary="Owns billing API.",
        created_by="alex",
    )
    assert embedder.calls == 1
    row = store._connect().execute(
        "SELECT embedding FROM responsibilities WHERE id = ?", (resp.id,)
    ).fetchone()
    assert row["embedding"] is None
    store.close()

    # 2. Postgres + external search: 0 store embed calls, NULL embedding, COALESCE in search SQL
    class _FakeCur:
        def __init__(self, conn, sample_row=None) -> None:
            self.conn = conn
            self.sample_row = sample_row
            self.description = None

        def __enter__(self):
            return self

        def __exit__(self, *args) -> bool:
            return False

        def execute(self, sql: str, params=None) -> None:
            self.conn.executed.append((sql, params))

        def fetchone(self):
            return self.sample_row

        def fetchall(self):
            return []

    class _FakeConn:
        closed = False

        def __init__(self, sample_row=None) -> None:
            self.executed: list[tuple[str, object]] = []
            self.sample_row = sample_row

        def cursor(self):
            return _FakeCur(self, sample_row=self.sample_row)

        def commit(self) -> None:
            pass

        def close(self) -> None:
            self.closed = True

    sample_row = {
        "id": "res_1",
        "relation": "owns",
        "summary": "Owns billing.",
        "p_name": "Alex",
        "p_handle": "alex",
        "p_role": None,
        "p_team": None,
        "s_name": "billing",
        "s_slug": "billing",
        "s_aliases_json": "[]",
        "s_description": "",
    }
    pg_embedder = CountingEmbedder()
    pg_conn = _FakeConn(sample_row=sample_row)
    pg_store = PostgresOrgStore(settings=cfg, embedder=pg_embedder, conn=pg_conn)
    with pg_conn.cursor() as cur:
        pg_store._reindex_responsibility(cur, "res_1")
    assert pg_embedder.calls == 0
    assert any("embedding = NULL" in sql for sql, _ in pg_conn.executed)

    pg_store.search_owners("billing")
    assert any("COALESCE(" in sql for sql, _ in pg_conn.executed)

    # 3. Azure SQL + external search: 0 store embed calls, None bound for embedding
    az_embedder = CountingEmbedder()
    az_conn = _FakeConn(sample_row=sample_row)
    az_store = AzureSqlOrgStore(settings=cfg, embedder=az_embedder, conn=az_conn)
    with az_conn.cursor() as cur:
        az_store._reindex_responsibility(cur, "res_1")
    assert az_embedder.calls == 0
    update_params = [params for sql, params in az_conn.executed if "SET search_text = ?, embedding = ?" in sql]
    assert len(update_params) == 1
    assert update_params[0][1] is None
