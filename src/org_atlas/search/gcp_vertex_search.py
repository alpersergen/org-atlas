"""Google Cloud Vertex AI Search (Discovery Engine) backend.

Uses the official Discovery Engine v1 REST API via ``httpx``.
Supports:
  - Explicit bearer token via ``ORG_ATLAS_GCP_ACCESS_TOKEN`` (handy for testing)
  - Application Default Credentials (Workload Identity / gcloud) when
    ``pip install "org-atlas[gcp]"`` is installed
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

_GCP_CLOUD_SCOPE = "https://www.googleapis.com/auth/cloud-platform"


def _parse_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


class GcpVertexSearchIndex:
    """SearchIndex backed by GCP Vertex AI Search / Discovery Engine data stores."""

    name = "gcp_vertex_search"

    def __init__(
        self,
        settings: Settings,
        store: OrgStore | None = None,
        embedder: EmbeddingProvider | None = None,
        *,
        http_client: httpx.Client | None = None,
    ) -> None:
        if not settings.gcp_project_id or not settings.gcp_search_datastore_id:
            raise ValueError(
                "GcpVertexSearchIndex requires ORG_ATLAS_GCP_PROJECT_ID and "
                "ORG_ATLAS_GCP_SEARCH_DATASTORE_ID."
            )
        self.settings = settings
        self.store = store
        self.embedder = embedder
        self.project_id = settings.gcp_project_id.strip()
        self.location = settings.gcp_search_location.strip()
        self.datastore_id = settings.gcp_search_datastore_id.strip()
        self.serving_config = settings.gcp_search_serving_config.strip()
        self.access_token = settings.gcp_access_token
        self._client = http_client or httpx.Client(timeout=20.0)
        self._credentials: Any = None

    def _base_host(self) -> str:
        prefix = f"{self.location}-" if self.location != "global" else ""
        return f"https://{prefix}discoveryengine.googleapis.com/v1"

    def _branch_path(self) -> str:
        return (
            f"projects/{self.project_id}/locations/{self.location}"
            f"/collections/default_collection/dataStores/{self.datastore_id}/branches/default_branch"
        )

    def _auth_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
            return headers

        try:
            import google.auth
            from google.auth.transport.requests import Request as GoogleAuthRequest
        except ImportError as exc:
            raise RuntimeError(
                "Set ORG_ATLAS_GCP_ACCESS_TOKEN or install GCP ADC support: "
                'pip install "org-atlas[gcp]"'
            ) from exc

        if self._credentials is None:
            self._credentials, _ = google.auth.default(scopes=[_GCP_CLOUD_SCOPE])
        if not self._credentials.valid:
            self._credentials.refresh(GoogleAuthRequest())
        headers["Authorization"] = f"Bearer {self._credentials.token}"
        return headers

    def ensure_index(self) -> None:
        """Verify the configured Discovery Engine data store is reachable."""
        url = (
            f"{self._base_host()}/projects/{self.project_id}/locations/{self.location}"
            f"/collections/default_collection/dataStores/{self.datastore_id}"
        )
        resp = self._client.get(url, headers=self._auth_headers())
        resp.raise_for_status()

    def index_document(self, doc: SearchDocument) -> None:
        """Upsert a structured responsibility document via PATCH (allowMissing=true)."""
        struct_data = doc.model_dump(mode="json")
        # Include canonical text for Vertex semantic indexing / query expansion
        struct_data["search_text"] = doc.to_embedding_text()

        url = f"{self._base_host()}/{self._branch_path()}/documents/{doc.id}?allowMissing=true"
        body = {
            "id": doc.id,
            "jsonData": json.dumps(struct_data),
        }
        resp = self._client.patch(url, headers=self._auth_headers(), json=body)
        resp.raise_for_status()

    def delete_document(self, document_id: str) -> None:
        url = f"{self._base_host()}/{self._branch_path()}/documents/{document_id}"
        resp = self._client.delete(url, headers=self._auth_headers())
        if resp.status_code == 404:
            return
        resp.raise_for_status()

    def _build_filter(
        self,
        *,
        subject_type: SubjectType | None,
        include_stale: bool,
    ) -> str | None:
        clauses: list[str] = []
        if subject_type:
            clauses.append(f'subject_type: ANY("{subject_type.value}")')
        if not include_stale:
            clauses.append('NOT status: ANY("stale")')
        return " AND ".join(clauses) if clauses else None

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        subject_type: SubjectType | None = None,
        include_stale: bool = True,
    ) -> list[SearchHit]:
        url = (
            f"{self._base_host()}/projects/{self.project_id}/locations/{self.location}"
            f"/collections/default_collection/dataStores/{self.datastore_id}"
            f"/servingConfigs/{self.serving_config}:search"
        )
        body: dict[str, Any] = {
            "query": query,
            "pageSize": limit,
            "queryExpansionSpec": {"condition": "AUTO"},
            "spellCorrectionSpec": {"mode": "AUTO"},
        }
        expr = self._build_filter(subject_type=subject_type, include_stale=include_stale)
        if expr:
            body["filter"] = expr

        resp = self._client.post(url, headers=self._auth_headers(), json=body)
        resp.raise_for_status()

        now = utc_now()
        stale_days = max(1, self.settings.stale_after_days)
        hits: list[SearchHit] = []
        results = resp.json().get("results", [])
        total = max(len(results), 1)
        for rank_idx, entry in enumerate(results):
            doc_obj = entry.get("document", {})
            if "jsonData" in doc_obj and isinstance(doc_obj["jsonData"], str):
                src = json.loads(doc_obj["jsonData"])
            else:
                src = doc_obj.get("structData", {})

            score = float(entry.get("modelScores", {}).get("relevance_score", {}).get("values", [0.0])[0])
            if score == 0.0:
                score = round(1.0 - (rank_idx / (total + 1)), 4)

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
                id=src.get("id") or doc_obj.get("id", ""),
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
                    score=round(score, 4),
                    keyword_score=round(score, 4),
                    semantic_score=round(score, 4),
                    freshness_factor=round(freshness, 4),
                    is_stale=is_stale,
                    responsibility=responsibility,
                    person=person,
                    subject=subject,
                    recent_evidence=[],
                )
            )
        return hits
