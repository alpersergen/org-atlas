"""Search index protocol and normalized document model.

Decoupling ``SearchIndex`` from ``OrgStore`` lets teams pair any structured
source of truth (SQLite, Postgres, Cosmos DB, DynamoDB) with any search/RAG
engine (local FTS5, Azure AI Search semantic ranker, AWS OpenSearch,
GCP Vertex AI Vector Search, Qdrant, etc.).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field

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

if TYPE_CHECKING:
    from org_atlas.storage.base import OrgStore


def parse_iso_dt(raw: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime."""
    if not raw:
        return None
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def build_search_hit(
    src: Mapping[str, Any],
    *,
    doc_id: str,
    score: float,
    keyword_score: float,
    semantic_score: float,
    stale_after_days: int,
    store: OrgStore | None = None,
    now: datetime | None = None,
) -> SearchHit:
    """Construct a SearchHit with shared staleness/freshness calculation."""
    ref_now = now or utc_now()
    stale_days = max(1, stale_after_days)
    status = ResponsibilityStatus(src.get("status", "inferred"))
    updated_at = parse_iso_dt(src.get("updated_at")) or ref_now
    last_verified_at = parse_iso_dt(src.get("last_verified_at"))
    anchor = last_verified_at or updated_at
    age_days = max(0.0, (ref_now - anchor).total_seconds() / 86400.0)
    is_stale = status == ResponsibilityStatus.STALE or age_days > stale_days
    freshness = max(0.35, 1.0 - (age_days / (stale_days * 2.5)))

    person = (
        store.get_person(src["person_handle"]) if store else None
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
        access_request_url=src.get("subject_access_request_url") or None,
        approval_group=src.get("subject_approval_group") or None,
    )
    responsibility = Responsibility(
        id=doc_id,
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
    return SearchHit(
        score=round(score, 4),
        keyword_score=round(keyword_score, 4),
        semantic_score=round(semantic_score, 4),
        freshness_factor=round(freshness, 4),
        is_stale=is_stale,
        responsibility=responsibility,
        person=person,
        subject=subject,
        recent_evidence=[],
    )


class SearchDocument(BaseModel):
    """Flat, search-engine-friendly representation of a responsibility edge."""

    id: str
    person_id: str
    person_handle: str
    person_name: str
    person_role: str = ""
    person_team: str = ""
    person_timezone: str = ""
    person_async_prefs: str = ""
    subject_id: str
    subject_slug: str
    subject_name: str
    subject_type: SubjectType
    subject_aliases: list[str] = Field(default_factory=list)
    subject_description: str = ""
    subject_access_request_url: str | None = None
    subject_approval_group: str | None = None
    relation: RelationType
    status: ResponsibilityStatus
    confidence: float
    summary: str
    evidence_count: int = 0
    last_verified_at: str | None = None
    updated_at: str

    def to_embedding_text(self) -> str:
        """Build the canonical text passed to an EmbeddingProvider."""
        aliases = " ".join(self.subject_aliases)
        return " ".join(
            part
            for part in [
                self.subject_name,
                self.subject_slug,
                aliases,
                self.subject_description,
                self.subject_approval_group,
                self.relation.value,
                self.summary,
                self.person_name,
                self.person_handle,
                self.person_role,
                self.person_team,
            ]
            if part
        )

    @classmethod
    def from_entities(
        cls,
        *,
        responsibility: Responsibility,
        person: Person,
        subject: Subject,
    ) -> SearchDocument:
        return cls(
            id=responsibility.id,
            person_id=person.id,
            person_handle=person.handle,
            person_name=person.name,
            person_role=person.role or "",
            person_team=person.team or "",
            person_timezone=person.timezone or "",
            person_async_prefs=person.async_prefs or "",
            subject_id=subject.id,
            subject_slug=subject.slug,
            subject_name=subject.name,
            subject_type=subject.type,
            subject_aliases=subject.aliases,
            subject_description=subject.description,
            subject_access_request_url=subject.access_request_url,
            subject_approval_group=subject.approval_group,
            relation=responsibility.relation,
            status=responsibility.status,
            confidence=responsibility.confidence,
            summary=responsibility.summary,
            evidence_count=responsibility.evidence_count,
            last_verified_at=(
                responsibility.last_verified_at.isoformat()
                if responsibility.last_verified_at
                else None
            ),
            updated_at=responsibility.updated_at.isoformat(),
        )


@runtime_checkable
class SearchIndex(Protocol):
    """Protocol implemented by local or cloud semantic search backends."""

    name: str

    def ensure_index(self) -> None:
        """Create or verify the backing search index / schema if needed."""
        ...

    def index_document(self, doc: SearchDocument) -> None:
        """Insert or update a single responsibility document."""
        ...

    def delete_document(self, document_id: str) -> None:
        """Remove a document from the index."""
        ...

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        subject_type: SubjectType | None = None,
        relation: RelationType | None = None,
        include_stale: bool = True,
    ) -> list[SearchHit]:
        """Run hybrid / semantic search and return ranked SearchHit objects."""
        ...
