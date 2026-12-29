"""Amazon OpenSearch / OpenSearch Serverless backend with hybrid BM25 + k-NN search.

Supports:
  - API key / bearer token auth via ``ORG_ATLAS_AWS_OPENSEARCH_API_KEY``
  - AWS SigV4 IAM signing (IAM roles, IRSA, SSO) when ``pip install "org-atlas[aws]"``
"""

from __future__ import annotations

import json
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


def _parse_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


class AwsOpenSearchIndex:
    """SearchIndex backed by Amazon OpenSearch Service or OpenSearch Serverless."""

    name = "aws_opensearch"

    def __init__(
        self,
        settings: Settings,
        store: OrgStore | None = None,
        embedder: EmbeddingProvider | None = None,
        *,
        http_client: httpx.Client | None = None,
    ) -> None:
        if not settings.aws_opensearch_endpoint:
            raise ValueError(
                "AwsOpenSearchIndex requires ORG_ATLAS_AWS_OPENSEARCH_ENDPOINT."
            )
        self.settings = settings
        self.store = store
        self.embedder = embedder
        self.endpoint = settings.aws_opensearch_endpoint.rstrip("/")
        self.index_name = settings.aws_opensearch_index_name
        self.region = settings.aws_region
        self.service_name = settings.aws_opensearch_service  # "es" or "aoss"
        self.api_key = settings.aws_opensearch_api_key
        self._client = http_client or httpx.Client(timeout=15.0)

    def _signed_headers(self, method: str, url: str, body: bytes) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
            return headers

        # AWS SigV4 signing via optional botocore (included with boto3 / org-atlas[aws])
        try:
            import botocore.session
            from botocore.auth import SigV4Auth
            from botocore.awsrequest import AWSRequest
        except ImportError as exc:
            raise RuntimeError(
                "Set ORG_ATLAS_AWS_OPENSEARCH_API_KEY or install AWS SigV4 support: "
                'pip install "org-atlas[aws]"'
            ) from exc

        session = botocore.session.get_session()
        credentials = session.get_credentials()
        if credentials is None:
            raise RuntimeError("No AWS credentials found for OpenSearch SigV4 signing.")
        aws_request = AWSRequest(
            method=method.upper(),
            url=url,
            data=body or None,
            headers=headers,
        )
        SigV4Auth(credentials.get_frozen_credentials(), self.service_name, self.region).add_auth(
            aws_request
        )
        return dict(aws_request.headers.items())

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> httpx.Response:
        url = f"{self.endpoint}{path}"
        body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        headers = self._signed_headers(method, url, body)
        return self._client.request(method, url, content=body if body else None, headers=headers)

    def build_index_mapping(self) -> dict[str, Any]:
        """Return an OpenSearch k-NN index mapping for Org Atlas responsibilities."""
        dims = self.embedder.dimensions if self.embedder else self.settings.embedding_dimensions
        return {
            "settings": {"index": {"knn": True}},
            "mappings": {
                "properties": {
                    "id": {"type": "keyword"},
                    "person_id": {"type": "keyword"},
                    "person_handle": {"type": "keyword"},
                    "person_name": {"type": "text"},
                    "person_role": {"type": "text"},
                    "person_team": {"type": "keyword"},
                    "person_timezone": {"type": "keyword"},
                    "person_async_prefs": {"type": "text"},
                    "subject_id": {"type": "keyword"},
                    "subject_slug": {"type": "keyword"},
                    "subject_name": {"type": "text", "fields": {"raw": {"type": "keyword"}}},
                    "subject_type": {"type": "keyword"},
                    "subject_aliases": {"type": "text"},
                    "subject_description": {"type": "text"},
                    "relation": {"type": "keyword"},
                    "status": {"type": "keyword"},
                    "confidence": {"type": "float"},
                    "summary": {"type": "text"},
                    "evidence_count": {"type": "integer"},
                    "last_verified_at": {"type": "date"},
                    "updated_at": {"type": "date"},
                    "summary_vector": {
                        "type": "knn_vector",
                        "dimension": dims,
                        "method": {"name": "hnsw", "space_type": "cosinesimil", "engine": "nmslib"},
                    },
                }
            },
        }

    def ensure_index(self) -> None:
        resp = self._request("PUT", f"/{self.index_name}", self.build_index_mapping())
        # Ignore 400 resource_already_exists_exception on idempotent reindex runs
        if resp.status_code == 400 and "resource_already_exists_exception" in resp.text:
            return
        resp.raise_for_status()

    def index_document(self, doc: SearchDocument) -> None:
        payload = doc.model_dump(mode="json")
        if self.embedder:
            payload["summary_vector"] = self.embedder.embed(doc.to_embedding_text())
        resp = self._request("PUT", f"/{self.index_name}/_doc/{doc.id}", payload)
        resp.raise_for_status()

    def delete_document(self, document_id: str) -> None:
        resp = self._request("DELETE", f"/{self.index_name}/_doc/{document_id}")
        if resp.status_code == 404:
            return
        resp.raise_for_status()

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        subject_type: SubjectType | None = None,
        include_stale: bool = True,
    ) -> list[SearchHit]:
        filters: list[dict[str, Any]] = []
        if subject_type:
            filters.append({"term": {"subject_type": subject_type.value}})
        if not include_stale:
            filters.append({"bool": {"must_not": [{"term": {"status": "stale"}}]}})

        should_clauses: list[dict[str, Any]] = []
        if query.strip():
            should_clauses.append(
                {
                    "multi_match": {
                        "query": query,
                        "fields": [
                            "subject_name^3",
                            "subject_aliases^2.5",
                            "summary^2",
                            "subject_description",
                            "person_name",
                            "person_role",
                            "person_team",
                        ],
                    }
                }
            )
            if self.embedder:
                should_clauses.append(
                    {
                        "knn": {
                            "summary_vector": {
                                "vector": self.embedder.embed(query),
                                "k": max(limit, 10),
                            }
                        }
                    }
                )

        dsl: dict[str, Any] = {
            "size": limit,
            "query": {
                "bool": {
                    "filter": filters,
                    "should": should_clauses or [{"match_all": {}}],
                    "minimum_should_match": 1 if should_clauses else 0,
                }
            },
        }
        resp = self._request("POST", f"/{self.index_name}/_search", dsl)
        resp.raise_for_status()

        now = utc_now()
        stale_days = max(1, self.settings.stale_after_days)
        hits: list[SearchHit] = []
        for entry in resp.json().get("hits", {}).get("hits", []):
            src = entry.get("_source", {})
            raw_score = float(entry.get("_score") or 0.0)
            status = ResponsibilityStatus(src.get("status", "inferred"))
            updated_at = _parse_dt(src.get("updated_at")) or now
            last_verified_at = _parse_dt(src.get("last_verified_at"))
            anchor = last_verified_at or updated_at
            age_days = max(0.0, (now - anchor).total_seconds() / 86400.0)
            is_stale = status == ResponsibilityStatus.STALE or age_days > stale_days
            freshness = max(0.35, 1.0 - (age_days / (stale_days * 2.5)))

            person = (
                self.store.get_person(src["person_handle"]) if self.store else None
            ) or Person(
                id=src.get("person_id") or src["person_handle"],
                handle=src["person_handle"],
                name=src.get("person_name") or src["person_handle"],
                role=src.get("person_role") or None,
                team=src.get("person_team") or None,
                timezone=src.get("person_timezone") or None,
                async_prefs=src.get("person_async_prefs") or None,
            )
            subject = Subject(
                id=src.get("subject_id") or src["subject_slug"],
                slug=src["subject_slug"],
                name=src["subject_name"],
                type=SubjectType(src.get("subject_type", "domain")),
                description=src.get("subject_description") or "",
                aliases=src.get("subject_aliases") or [],
            )
            responsibility = Responsibility(
                id=src.get("id") or entry.get("_id", ""),
                person_id=person.id,
                person_handle=person.handle,
                person_name=person.name,
                subject_id=subject.id,
                subject_slug=subject.slug,
                subject_name=subject.name,
                subject_type=subject.type,
                relation=RelationType(src.get("relation", "knows")),
                summary=src.get("summary", ""),
                confidence=float(src.get("confidence", 0.55)),
                status=status,
                evidence_count=int(src.get("evidence_count", 0)),
                last_verified_at=last_verified_at,
                updated_at=updated_at,
            )
            hits.append(
                SearchHit(
                    score=round(raw_score, 4),
                    keyword_score=round(raw_score, 4),
                    semantic_score=round(raw_score, 4),
                    freshness_factor=round(freshness, 4),
                    is_stale=is_stale,
                    responsibility=responsibility,
                    person=person,
                    subject=subject,
                    recent_evidence=[],
                )
            )
        return hits
