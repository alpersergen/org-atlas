"""Service facade keeping OrgStore and pluggable SearchIndex in sync."""

from __future__ import annotations

from org_atlas.models import (
    DecisionRecord,
    DecisionStatus,
    EvidenceRecord,
    InteractionType,
    OrgChartNode,
    Person,
    PersonProfile,
    RelationType,
    Responsibility,
    ResponsibilityStatus,
    SearchHit,
    Subject,
    SubjectInteraction,
    SubjectType,
    SystemTopology,
)
from org_atlas.search.base import SearchDocument, SearchIndex
from org_atlas.storage.base import OrgStore
from org_atlas.telemetry import record_index_error


class OrgAtlasService:
    """Coordinates structured storage writes with any external SearchIndex."""

    def __init__(self, store: OrgStore, search_index: SearchIndex) -> None:
        self.store = store
        self.search_index = search_index

    def _sync_responsibility(
        self,
        resp: Responsibility,
        *,
        person: Person | None = None,
        subjects: dict[str, Subject] | None = None,
    ) -> None:
        resolved_person = person if person is not None else self.store.get_person(resp.person_handle)
        resolved_subjects = (
            subjects if subjects is not None else {s.id: s for s in self.store.list_subjects()}
        )
        subject = resolved_subjects.get(resp.subject_id)
        if not resolved_person or not subject:
            return
        doc = SearchDocument.from_entities(
            responsibility=resp,
            person=resolved_person,
            subject=subject,
        )
        try:
            self.search_index.index_document(doc)
        except Exception:
            record_index_error(getattr(self.search_index, "name", "unknown"), "index_document")
            raise

    def _sync_person_responsibilities(self, handle: str) -> None:
        person = self.store.get_person(handle)
        if person is None:
            return
        subjects = {s.id: s for s in self.store.list_subjects()}
        for resp in self.store.list_responsibilities(person_handle=handle, limit=500):
            self._sync_responsibility(resp, person=person, subjects=subjects)

    def search_owners(
        self,
        query: str,
        *,
        limit: int = 10,
        subject_type: SubjectType | None = None,
        relation: RelationType | None = None,
        include_stale: bool = True,
    ) -> list[SearchHit]:
        return self.search_index.search(
            query,
            limit=limit,
            subject_type=subject_type,
            relation=relation,
            include_stale=include_stale,
        )

    def propose_responsibility(
        self,
        *,
        person_handle: str,
        person_name: str | None = None,
        subject_name: str,
        subject_type: SubjectType = SubjectType.DOMAIN,
        relation: RelationType = RelationType.KNOWS,
        summary: str,
        source: str = "agent_update",
        reference_ref: str | None = None,
        created_by: str,
        status: ResponsibilityStatus = ResponsibilityStatus.INFERRED,
        confidence: float | None = None,
        access_request_url: str | None = None,
        approval_group: str | None = None,
    ) -> tuple[Responsibility, EvidenceRecord]:
        resp, ev = self.store.propose_responsibility(
            person_handle=person_handle,
            person_name=person_name,
            subject_name=subject_name,
            subject_type=subject_type,
            relation=relation,
            summary=summary,
            source=source,
            reference_ref=reference_ref,
            created_by=created_by,
            status=status,
            confidence=confidence,
            access_request_url=access_request_url,
            approval_group=approval_group,
        )
        self._sync_responsibility(resp)
        return resp, ev

    def confirm_responsibility(
        self,
        *,
        responsibility_id: str,
        confirmed_by: str,
        summary: str | None = None,
        relation: RelationType | None = None,
    ) -> Responsibility | None:
        updated = self.store.confirm_responsibility(
            responsibility_id=responsibility_id,
            confirmed_by=confirmed_by,
            summary=summary,
            relation=relation,
        )
        if updated:
            self._sync_responsibility(updated)
        return updated

    def flag_stale(
        self,
        *,
        responsibility_id: str,
        flagged_by: str,
        reason: str,
    ) -> Responsibility | None:
        updated = self.store.flag_stale(
            responsibility_id=responsibility_id,
            flagged_by=flagged_by,
            reason=reason,
        )
        if updated:
            self._sync_responsibility(updated)
        return updated

    def has_evidence(self, *, source: str, reference_ref: str) -> bool:
        return self.store.has_evidence(source=source, reference_ref=reference_ref)

    def upsert_person(self, **kwargs) -> Person:
        person = self.store.upsert_person(**kwargs)
        self._sync_person_responsibilities(person.handle)
        return person

    def upsert_subject(self, **kwargs) -> Subject:
        return self.store.upsert_subject(**kwargs)

    def get_person(self, handle_or_id: str) -> Person | None:
        return self.store.get_person(handle_or_id)

    def list_people(self, team: str | None = None) -> list[Person]:
        return self.store.list_people(team=team)

    def get_person_profile(self, handle_or_id: str) -> PersonProfile | None:
        return self.store.get_person_profile(handle_or_id)

    def get_org_chart(
        self,
        root_handle: str | None = None,
        team: str | None = None,
        max_depth: int = 4,
    ) -> list[OrgChartNode]:
        return self.store.get_org_chart(root_handle=root_handle, team=team, max_depth=max_depth)

    def list_responsibilities(
        self,
        *,
        status: ResponsibilityStatus | None = None,
        person_handle: str | None = None,
        limit: int = 50,
    ) -> list[Responsibility]:
        return self.store.list_responsibilities(
            status=status,
            person_handle=person_handle,
            limit=limit,
        )

    def reindex_all(self, *, ensure_index: bool = True) -> int:
        """Backfill every responsibility from OrgStore into the active SearchIndex."""
        if ensure_index:
            self.search_index.ensure_index()
        people = {p.handle: p for p in self.store.list_people()}
        subjects = {s.id: s for s in self.store.list_subjects()}
        docs: list[SearchDocument] = []
        for resp in self.store.list_responsibilities(limit=10000):
            person = people.get(resp.person_handle)
            subject = subjects.get(resp.subject_id)
            if not person or not subject:
                continue
            docs.append(
                SearchDocument.from_entities(
                    responsibility=resp,
                    person=person,
                    subject=subject,
                )
            )
        batch = getattr(self.search_index, "index_documents", None)
        if batch:
            batch(docs)
        else:
            for doc in docs:
                self.search_index.index_document(doc)
        return len(docs)

    def upsert_decision(
        self,
        *,
        subject_name: str,
        subject_type: SubjectType = SubjectType.REPO,
        adr_key: str,
        title: str,
        context: str,
        decision: str,
        consequences: str = "",
        status: DecisionStatus = DecisionStatus.PROPOSED,
        author_handle: str | None = None,
        source: str = "agent_update",
        source_path: str | None = None,
        source_url: str | None = None,
        decided_at: str | None = None,
    ) -> DecisionRecord:
        return self.store.upsert_decision(
            subject_name=subject_name,
            subject_type=subject_type,
            adr_key=adr_key,
            title=title,
            context=context,
            decision=decision,
            consequences=consequences,
            status=status,
            author_handle=author_handle,
            source=source,
            source_path=source_path,
            source_url=source_url,
            decided_at=decided_at,
        )

    def list_decisions(
        self,
        *,
        subject: str | None = None,
        status: DecisionStatus | None = None,
        query: str | None = None,
        limit: int = 50,
    ) -> list[DecisionRecord]:
        return self.store.list_decisions(
            subject=subject,
            status=status,
            query=query,
            limit=limit,
        )

    def update_decision_status(
        self,
        *,
        decision_id: str,
        status: DecisionStatus,
    ) -> DecisionRecord | None:
        return self.store.update_decision_status(decision_id=decision_id, status=status)

    def propose_interaction(
        self,
        *,
        source_subject_name: str,
        source_subject_type: SubjectType = SubjectType.REPO,
        target_subject_name: str,
        target_subject_type: SubjectType = SubjectType.SERVICE,
        relation: InteractionType,
        summary: str,
        protocol: str | None = None,
        source: str = "agent_update",
        reference_ref: str | None = None,
        created_by: str,
        status: ResponsibilityStatus = ResponsibilityStatus.INFERRED,
        confidence: float | None = None,
    ) -> SubjectInteraction:
        return self.store.propose_interaction(
            source_subject_name=source_subject_name,
            source_subject_type=source_subject_type,
            target_subject_name=target_subject_name,
            target_subject_type=target_subject_type,
            relation=relation,
            summary=summary,
            protocol=protocol,
            source=source,
            reference_ref=reference_ref,
            created_by=created_by,
            status=status,
            confidence=confidence,
        )

    def list_interactions(
        self,
        *,
        subject: str | None = None,
        status: ResponsibilityStatus | None = None,
        limit: int = 100,
    ) -> list[SubjectInteraction]:
        return self.store.list_interactions(subject=subject, status=status, limit=limit)

    def confirm_interaction(
        self,
        *,
        interaction_id: str,
        confirmed_by: str,
        summary: str | None = None,
        protocol: str | None = None,
    ) -> SubjectInteraction | None:
        return self.store.confirm_interaction(
            interaction_id=interaction_id,
            confirmed_by=confirmed_by,
            summary=summary,
            protocol=protocol,
        )

    def flag_interaction_stale(
        self,
        *,
        interaction_id: str,
        flagged_by: str,
        reason: str,
    ) -> SubjectInteraction | None:
        return self.store.flag_interaction_stale(
            interaction_id=interaction_id,
            flagged_by=flagged_by,
            reason=reason,
        )

    def get_system_topology(self, subject_name_or_slug: str) -> SystemTopology | None:
        return self.store.get_system_topology(subject_name_or_slug)
