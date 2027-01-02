"""Default SearchIndex that delegates directly to the backing OrgStore."""

from __future__ import annotations

from org_atlas.config import Settings
from org_atlas.embeddings.base import EmbeddingProvider
from org_atlas.models import RelationType, SearchHit, SubjectType
from org_atlas.search.base import SearchDocument
from org_atlas.storage.base import OrgStore


class StoreBackedSearchIndex:
    """Zero-config search index backed by SQLite FTS5 + vector blobs (or similar store)."""

    name = "store"

    def __init__(
        self,
        settings: Settings | None = None,
        store: OrgStore | None = None,
        embedder: EmbeddingProvider | None = None,
    ) -> None:
        if store is None:
            raise ValueError("StoreBackedSearchIndex requires a backing OrgStore.")
        self.settings = settings
        self.store = store
        self.embedder = embedder

    def ensure_index(self) -> None:
        # Maintained directly by the store schema.
        return None

    def index_document(self, doc: SearchDocument) -> None:
        # Already indexed atomically inside the store transaction.
        return None

    def delete_document(self, document_id: str) -> None:
        return None

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        subject_type: SubjectType | None = None,
        relation: RelationType | None = None,
        include_stale: bool = True,
    ) -> list[SearchHit]:
        return self.store.search_owners(
            query,
            limit=limit,
            subject_type=subject_type,
            relation=relation,
            include_stale=include_stale,
        )
