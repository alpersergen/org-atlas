"""Search index protocol and normalized document model.

Decoupling ``SearchIndex`` from ``OrgStore`` lets teams pair any structured
source of truth (SQLite, Postgres, Cosmos DB, DynamoDB) with any search/RAG
engine (local FTS5, Azure AI Search semantic ranker, AWS OpenSearch,
GCP Vertex AI Vector Search, Qdrant, etc.).
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from pydantic import BaseModel, Field

from org_atlas.models import (
    Person,
    RelationType,
    Responsibility,
    ResponsibilityStatus,
    SearchHit,
    Subject,
    SubjectType,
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
        include_stale: bool = True,
    ) -> list[SearchHit]:
        """Run hybrid / semantic search and return ranked SearchHit objects."""
        ...
