"""Azure AI Search backend with hybrid keyword, vector, and semantic ranker support.

Uses the official Azure AI Search REST API via ``httpx`` so it works with zero
extra SDK dependencies when authenticating via API key, or with passwordless
Entra ID / Managed Identity when ``pip install "org-atlas[azure]"`` is installed.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import httpx

from org_atlas.config import Settings
from org_atlas.embeddings.base import EmbeddingProvider
from org_atlas.models import (
    Person,
    RelationType,
    Responsibility,
    ResponsibilityStatus,
    SearchHit,
    Subject,
    SubjectType,
    utc_now,
)
from org_atlas.search.base import SearchDocument
from org_atlas.storage.base import OrgStore

_SEARCH_SCOPE = "https://search.azure.com/.default"


def _parse_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


class AzureAISearchIndex:
    """SearchIndex backed by Azure AI Search (keyword + vector + semantic ranker)."""

    name = "azure_ai_search"

    def __init__(
        self,
        settings: Settings,
        store: OrgStore | None = None,
        embedder: EmbeddingProvider | None = None,
        *,
        http_client: httpx.Client | None = None,
    ) -> None:
        if not settings.azure_search_endpoint:
            raise ValueError(
                "AzureAISearchIndex requires ORG_ATLAS_AZURE_SEARCH_ENDPOINT."
            )
        self.settings = settings
        self.store = store
        self.embedder = embedder
        self.endpoint = settings.azure_search_endpoint.rstrip("/")
        self.index_name = settings.azure_search_index_name
        self.api_version = settings.azure_search_api_version
        self.api_key = settings.azure_search_api_key
        self.semantic_config = settings.azure_search_semantic_config
        self.use_semantic = settings.azure_search_use_semantic
        self.integrated_vectorization = settings.azure_search_integrated_vectorization
        self.vectorizer_name = settings.azure_search_vectorizer_name or "org-atlas-vectorizer"
        if self.integrated_vectorization and (
            not settings.azure_openai_endpoint or settings.embedding_provider != "azure_openai"
        ):
            raise ValueError(
                "Integrated vectorization requires ORG_ATLAS_EMBEDDING_PROVIDER=azure_openai and "
                "ORG_ATLAS_AZURE_OPENAI_ENDPOINT (documents and queries must use the same deployment)."
            )
        self._client = http_client or httpx.Client(timeout=15.0)
        self._credential: Any = None

    def _auth_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["api-key"] = self.api_key
            return headers

        # Passwordless Entra ID / Managed Identity fallback
        if self._credential is None:
            try:
                from azure.identity import DefaultAzureCredential
            except ImportError as exc:
                raise RuntimeError(
                    "Set ORG_ATLAS_AZURE_SEARCH_API_KEY or install Managed Identity support: "
                    'pip install "org-atlas[azure]"'
                ) from exc
            self._credential = DefaultAzureCredential()
        token = self._credential.get_token(_SEARCH_SCOPE).token
        headers["Authorization"] = f"Bearer {token}"
        return headers

    def _url(self, suffix: str) -> str:
        return f"{self.endpoint}{suffix}?api-version={self.api_version}"

    def build_index_schema(self) -> dict[str, Any]:
        """Return the Azure AI Search index schema definition."""
        dims = self.embedder.dimensions if self.embedder else self.settings.embedding_dimensions
        schema: dict[str, Any] = {
            "name": self.index_name,
            "fields": [
                {"name": "id", "type": "Edm.String", "key": True, "filterable": True},
                {"name": "person_id", "type": "Edm.String", "filterable": True},
                {"name": "person_handle", "type": "Edm.String", "searchable": True, "filterable": True},
                {"name": "person_name", "type": "Edm.String", "searchable": True},
                {"name": "person_role", "type": "Edm.String", "searchable": True},
                {"name": "person_team", "type": "Edm.String", "searchable": True, "filterable": True},
                {"name": "person_timezone", "type": "Edm.String", "filterable": True},
                {"name": "person_async_prefs", "type": "Edm.String", "searchable": True},
                {"name": "subject_id", "type": "Edm.String", "filterable": True},
                {"name": "subject_slug", "type": "Edm.String", "searchable": True, "filterable": True},
                {"name": "subject_name", "type": "Edm.String", "searchable": True, "filterable": True},
                {"name": "subject_type", "type": "Edm.String", "filterable": True},
                {"name": "subject_aliases", "type": "Collection(Edm.String)", "searchable": True},
                {"name": "subject_description", "type": "Edm.String", "searchable": True},
                {"name": "relation", "type": "Edm.String", "searchable": True, "filterable": True},
                {"name": "status", "type": "Edm.String", "filterable": True},
                {"name": "confidence", "type": "Edm.Double", "filterable": True, "sortable": True},
                {"name": "summary", "type": "Edm.String", "searchable": True},
                {"name": "evidence_count", "type": "Edm.Int32", "filterable": True},
                {"name": "last_verified_at", "type": "Edm.String", "filterable": True},
                {"name": "updated_at", "type": "Edm.String", "filterable": True, "sortable": True},
                {
                    "name": "summary_vector",
                    "type": "Collection(Edm.Single)",
                    "searchable": True,
                    "dimensions": dims,
                    "vectorSearchProfile": "org-atlas-hnsw-profile",
                },
            ],
            "vectorSearch": {
                "algorithms": [{"name": "org-atlas-hnsw", "kind": "hnsw"}],
                "profiles": [
                    {
                        "name": "org-atlas-hnsw-profile",
                        "algorithm": "org-atlas-hnsw",
                    }
                ],
            },
        }
        if self.integrated_vectorization:
            aoai: dict[str, Any] = {
                "resourceUri": self.settings.azure_openai_endpoint.rstrip("/"),
                "deploymentId": self.settings.azure_openai_embedding_deployment,
                "modelName": self.settings.azure_openai_embedding_model,
            }
            if self.settings.azure_openai_api_key:
                aoai["apiKey"] = self.settings.azure_openai_api_key
            # Without apiKey the search service's managed identity calls Azure OpenAI
            schema["vectorSearch"]["vectorizers"] = [
                {"name": self.vectorizer_name, "kind": "azureOpenAI", "azureOpenAIParameters": aoai}
            ]
            schema["vectorSearch"]["profiles"][0]["vectorizer"] = self.vectorizer_name
        if self.semantic_config:
            schema["semantic"] = {
                "configurations": [
                    {
                        "name": self.semantic_config,
                        "prioritizedFields": {
                            "titleField": {"fieldName": "subject_name"},
                            "prioritizedContentFields": [
                                {"fieldName": "summary"},
                                {"fieldName": "subject_description"},
                            ],
                            "prioritizedKeywordsFields": [
                                {"fieldName": "subject_aliases"},
                                {"fieldName": "person_team"},
                            ],
                        },
                    }
                ]
            }
        return schema

    def ensure_index(self) -> None:
        resp = self._client.put(
            self._url(f"/indexes/{self.index_name}"),
            headers=self._auth_headers(),
            json=self.build_index_schema(),
        )
        resp.raise_for_status()

    def _to_payload(self, doc: SearchDocument, vector: list[float] | None) -> dict[str, Any]:
        payload_doc = doc.model_dump(mode="json")
        if vector is not None:
            payload_doc["summary_vector"] = vector
        payload_doc["@search.action"] = "mergeOrUpload"
        return payload_doc

    def index_document(self, doc: SearchDocument) -> None:
        self.index_documents([doc])

    def index_documents(self, docs: list[SearchDocument]) -> None:
        """Upload documents in ``azure_search_batch_size`` chunks (embedding each chunk in one call)."""
        size = max(1, self.settings.azure_search_batch_size)
        for start in range(0, len(docs), size):
            chunk = docs[start : start + size]
            vectors: list[list[float] | None] = [None] * len(chunk)
            if self.embedder:
                texts = [d.to_embedding_text() for d in chunk]
                embed_batch = getattr(self.embedder, "embed_batch", None)
                vectors = embed_batch(texts) if embed_batch else [self.embedder.embed(t) for t in texts]
            resp = self._client.post(
                self._url(f"/indexes/{self.index_name}/docs/index"),
                headers=self._auth_headers(),
                json={"value": [self._to_payload(d, v) for d, v in zip(chunk, vectors)]},
            )
            resp.raise_for_status()

    def delete_document(self, document_id: str) -> None:
        resp = self._client.post(
            self._url(f"/indexes/{self.index_name}/docs/index"),
            headers=self._auth_headers(),
            json={"value": [{"@search.action": "delete", "id": document_id}]},
        )
        resp.raise_for_status()

    def _build_filter(
        self,
        *,
        subject_type: SubjectType | None,
        include_stale: bool,
    ) -> str | None:
        clauses: list[str] = []
        if subject_type:
            clauses.append(f"subject_type eq '{subject_type.value}'")
        if not include_stale:
            clauses.append("status ne 'stale'")
        return " and ".join(clauses) if clauses else None

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        subject_type: SubjectType | None = None,
        include_stale: bool = True,
    ) -> list[SearchHit]:
        body: dict[str, Any] = {
            "search": query or "*",
            "top": limit,
        }
        odata_filter = self._build_filter(
            subject_type=subject_type,
            include_stale=include_stale,
        )
        if odata_filter:
            body["filter"] = odata_filter

        if self.use_semantic and self.semantic_config and query.strip():
            body["queryType"] = "semantic"
            body["semanticConfiguration"] = self.semantic_config

        if self.integrated_vectorization and query.strip():
            # Azure AI Search embeds the query server-side with the index vectorizer
            body["vectorQueries"] = [
                {"kind": "text", "text": query, "fields": "summary_vector", "k": max(limit, 10)}
            ]
        elif self.embedder and query.strip():
            body["vectorQueries"] = [
                {
                    "kind": "vector",
                    "vector": self.embedder.embed(query),
                    "fields": "summary_vector",
                    "k": max(limit, 10),
                }
            ]

        url = self._url(f"/indexes/{self.index_name}/docs/search")
        resp = self._client.post(url, headers=self._auth_headers(), json=body)
        if (
            resp.status_code == 400
            and body.get("queryType") == "semantic"
            and self.settings.azure_search_semantic_fallback
        ):
            # Semantic ranker disabled on this service/tier: retry as plain hybrid search
            body.pop("queryType")
            body.pop("semanticConfiguration", None)
            resp = self._client.post(url, headers=self._auth_headers(), json=body)
        resp.raise_for_status()
        data = resp.json()

        now = utc_now()
        stale_days = max(1, self.settings.stale_after_days)
        hits: list[SearchHit] = []
        for item in data.get("value", []):
            raw_score = float(item.get("@search.rerankerScore") or item.get("@search.score") or 0.0)
            status = ResponsibilityStatus(item.get("status", "inferred"))
            updated_at = _parse_dt(item.get("updated_at")) or now
            last_verified_at = _parse_dt(item.get("last_verified_at"))
            anchor = last_verified_at or updated_at
            age_days = max(0.0, (now - anchor).total_seconds() / 86400.0)
            is_stale = status == ResponsibilityStatus.STALE or age_days > stale_days
            freshness = max(0.35, 1.0 - (age_days / (stale_days * 2.5)))

            person = (
                self.store.get_person(item["person_handle"]) if self.store else None
            ) or Person(
                id=item.get("person_id") or item["person_handle"],
                handle=item["person_handle"],
                name=item.get("person_name") or item["person_handle"],
                role=item.get("person_role") or None,
                team=item.get("person_team") or None,
                timezone=item.get("person_timezone") or None,
                async_prefs=item.get("person_async_prefs") or None,
            )
            subject = Subject(
                id=item.get("subject_id") or item["subject_slug"],
                slug=item["subject_slug"],
                name=item["subject_name"],
                type=SubjectType(item.get("subject_type", "domain")),
                description=item.get("subject_description") or "",
                aliases=item.get("subject_aliases") or [],
            )
            responsibility = Responsibility(
                id=item["id"],
                person_id=person.id,
                person_handle=person.handle,
                person_name=person.name,
                subject_id=subject.id,
                subject_slug=subject.slug,
                subject_name=subject.name,
                subject_type=subject.type,
                relation=RelationType(item.get("relation", "knows")),
                summary=item.get("summary", ""),
                confidence=float(item.get("confidence", 0.55)),
                status=status,
                evidence_count=int(item.get("evidence_count", 0)),
                last_verified_at=last_verified_at,
                updated_at=updated_at,
            )
            hits.append(
                SearchHit(
                    score=round(raw_score, 4),
                    keyword_score=round(float(item.get("@search.score") or 0.0), 4),
                    semantic_score=round(float(item.get("@search.rerankerScore") or 0.0), 4),
                    freshness_factor=round(freshness, 4),
                    is_stale=is_stale,
                    responsibility=responsibility,
                    person=person,
                    subject=subject,
                    recent_evidence=[],
                )
            )
        return hits
