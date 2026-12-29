"""Tests for AWS and GCP auth, search, and embedding providers."""

import io
import json

import httpx

from org_atlas.auth.oidc import AwsCognitoAuthProvider, GcpIdentityAuthProvider
from org_atlas.config import Settings
from org_atlas.embeddings.aws_bedrock import AwsBedrockEmbeddingProvider
from org_atlas.embeddings.gcp_vertex import GcpVertexEmbeddingProvider
from org_atlas.embeddings.local import LocalHashEmbeddingProvider
from org_atlas.models import RelationType, SubjectType
from org_atlas.registry import list_providers
from org_atlas.search.aws_opensearch import AwsOpenSearchIndex
from org_atlas.search.base import SearchDocument
from org_atlas.search.gcp_vertex_search import GcpVertexSearchIndex


def _sample_doc() -> SearchDocument:
    return SearchDocument(
        id="res_42",
        person_id="per_1",
        person_handle="alex",
        person_name="Alex Rivera",
        person_role="Staff Platform Engineer",
        person_team="Platform",
        subject_id="sub_1",
        subject_slug="k8s-platform",
        subject_name="k8s-platform",
        subject_type=SubjectType.TOOL,
        subject_aliases=["kubernetes", "terraform"],
        subject_description="EKS/GKE clusters and Helm rollouts",
        relation=RelationType.OWNS,
        status="verified",
        confidence=0.95,
        summary="Owns cluster upgrades and Terraform modules.",
        evidence_count=2,
        updated_at="2026-12-20T10:00:00+00:00",
    )


def test_aws_and_gcp_entry_points_registered():
    assert "aws_cognito" in list_providers("org_atlas.auth")
    assert "gcp_identity" in list_providers("org_atlas.auth")
    assert "aws_opensearch" in list_providers("org_atlas.search")
    assert "gcp_vertex_search" in list_providers("org_atlas.search")
    assert "aws_bedrock" in list_providers("org_atlas.embeddings")
    assert "gcp_vertex" in list_providers("org_atlas.embeddings")


def test_aws_cognito_and_gcp_identity_auth_presets():
    aws_cfg = Settings(
        aws_region="eu-west-1",
        aws_cognito_user_pool_id="eu-west-1_ABC123",
        aws_cognito_client_id="client-xyz",
    )
    cognito = AwsCognitoAuthProvider(aws_cfg)
    assert cognito.settings.oidc_issuer == "https://cognito-idp.eu-west-1.amazonaws.com/eu-west-1_ABC123"
    assert cognito.settings.oidc_jwks_url.endswith("/.well-known/jwks.json")
    assert cognito.settings.oidc_audience == "client-xyz"
    assert cognito.settings.oidc_handle_claim == "cognito:username"

    gcp_cfg = Settings(gcp_project_id="my-org-proj")
    gcp_auth = GcpIdentityAuthProvider(gcp_cfg)
    assert gcp_auth.settings.oidc_issuer == "https://securetoken.google.com/my-org-proj"
    assert gcp_auth.settings.oidc_audience == "my-org-proj"
    assert "securetoken@system.gserviceaccount.com" in gcp_auth.settings.oidc_jwks_url


def test_aws_opensearch_index_and_hybrid_search():
    calls: list[tuple[str, str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        calls.append((request.method, str(request.url), body))
        if request.url.path.endswith("/_search"):
            return httpx.Response(
                200,
                json={
                    "hits": {
                        "hits": [
                            {
                                "_id": "res_42",
                                "_score": 2.75,
                                "_source": _sample_doc().model_dump(mode="json"),
                            }
                        ]
                    }
                },
            )
        return httpx.Response(200, json={"acknowledged": True})

    cfg = Settings(
        aws_opensearch_endpoint="https://search-demo.us-east-1.es.amazonaws.com",
        aws_opensearch_index_name="org-atlas-aws",
        aws_opensearch_api_key="os-token",
        embedding_dimensions=8,
    )
    index = AwsOpenSearchIndex(
        cfg,
        embedder=LocalHashEmbeddingProvider(dimensions=8),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    index.ensure_index()
    assert calls[0][0] == "PUT"
    assert calls[0][2]["mappings"]["properties"]["summary_vector"]["dimension"] == 8

    index.index_document(_sample_doc())
    assert calls[1][1].endswith("/org-atlas-aws/_doc/res_42")
    assert len(calls[1][2]["summary_vector"]) == 8

    hits = index.search("kubernetes upgrades", subject_type=SubjectType.TOOL, include_stale=False)
    assert len(hits) == 1
    assert hits[0].person.handle == "alex"
    assert hits[0].score == 2.75
    should = calls[2][2]["query"]["bool"]["should"]
    assert any("multi_match" in c for c in should)
    assert any("knn" in c for c in should)

    index.delete_document("res_42")
    assert calls[3][0] == "DELETE"


def test_aws_bedrock_embeddings_with_fake_client():
    seen = {}

    class FakeBedrock:
        def invoke_model(self, **kwargs):
            seen.update(kwargs)
            return {"body": io.BytesIO(json.dumps({"embedding": [0.1, 0.2, 0.3, 0.4]}).encode())}

    cfg = Settings(embedding_dimensions=4)
    provider = AwsBedrockEmbeddingProvider(cfg, bedrock_client=FakeBedrock())
    vecs = provider.embed_batch(["platform infra"])

    assert vecs == [[0.1, 0.2, 0.3, 0.4]]
    assert seen["modelId"] == "amazon.titan-embed-text-v2:0"
    sent = json.loads(seen["body"])
    assert sent["dimensions"] == 4
    assert sent["normalize"] is True


def test_gcp_vertex_search_and_embeddings():
    calls: list[tuple[str, str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        calls.append((request.method, str(request.url), body))
        assert request.headers.get("Authorization") == "Bearer gcp-test-token"
        if ":predict" in str(request.url):
            return httpx.Response(
                200,
                json={"predictions": [{"embeddings": {"values": [0.5, 0.5, 0.7]}}]},
            )
        if ":search" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "modelScores": {"relevance_score": {"values": [0.91]}},
                            "document": {
                                "id": "res_42",
                                "jsonData": json.dumps(_sample_doc().model_dump(mode="json")),
                            },
                        }
                    ]
                },
            )
        return httpx.Response(200, json={})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    cfg = Settings(
        gcp_project_id="my-org-proj",
        gcp_location="europe-west1",
        gcp_search_location="global",
        gcp_search_datastore_id="org-atlas-ds",
        gcp_access_token="gcp-test-token",
        embedding_dimensions=3,
    )

    embedder = GcpVertexEmbeddingProvider(cfg, http_client=client)
    assert embedder.embed("terraform modules") == [0.5, 0.5, 0.7]
    assert "europe-west1-aiplatform.googleapis.com" in calls[0][1]
    assert calls[0][2]["parameters"]["outputDimensionality"] == 3

    index = GcpVertexSearchIndex(cfg, embedder=embedder, http_client=client)
    index.ensure_index()
    assert calls[1][0] == "GET"

    index.index_document(_sample_doc())
    assert calls[2][0] == "PATCH"
    assert "allowMissing=true" in calls[2][1]

    hits = index.search("helm rollouts", subject_type=SubjectType.TOOL, include_stale=False)
    assert len(hits) == 1
    assert hits[0].person.handle == "alex"
    assert hits[0].score == 0.91
    assert calls[3][2]["filter"] == 'subject_type: ANY("tool") AND NOT status: ANY("stale")'

    index.delete_document("res_42")
    assert calls[4][0] == "DELETE"
