"""Storage backend protocol."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from org_atlas.models import (
    ApiTokenRecord,
    EvidenceRecord,
    OrgChartNode,
    Person,
    PersonProfile,
    RelationType,
    Responsibility,
    ResponsibilityStatus,
    SearchHit,
    Subject,
    SubjectType,
)


@runtime_checkable
class OrgStore(Protocol):
    """Protocol implemented by SQLite, Postgres/pgvector, or custom org stores."""

    def initialize(self) -> None: ...

    def close(self) -> None: ...

    # People
    def upsert_person(
        self,
        *,
        handle: str,
        name: str,
        email: str | None = None,
        role: str | None = None,
        team: str | None = None,
        manager_handle: str | None = None,
        timezone: str | None = None,
        async_prefs: str | None = None,
        active: bool = True,
    ) -> Person: ...

    def get_person(self, handle_or_id: str) -> Person | None: ...

    def list_people(self, team: str | None = None) -> list[Person]: ...

    def get_person_profile(self, handle_or_id: str) -> PersonProfile | None: ...

    def get_org_chart(
        self,
        root_handle: str | None = None,
        team: str | None = None,
        max_depth: int = 4,
    ) -> list[OrgChartNode]: ...

    # Subjects
    def upsert_subject(
        self,
        *,
        name: str,
        type: SubjectType = SubjectType.DOMAIN,
        description: str = "",
        aliases: list[str] | None = None,
    ) -> Subject: ...

    def list_subjects(self) -> list[Subject]: ...

    # Responsibilities & evidence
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
    ) -> tuple[Responsibility, EvidenceRecord]: ...

    def confirm_responsibility(
        self,
        *,
        responsibility_id: str,
        confirmed_by: str,
        summary: str | None = None,
        relation: RelationType | None = None,
    ) -> Responsibility | None: ...

    def flag_stale(
        self,
        *,
        responsibility_id: str,
        flagged_by: str,
        reason: str,
    ) -> Responsibility | None: ...

    def has_evidence(self, *, source: str, reference_ref: str) -> bool:
        """Return True if evidence with this source/reference was already recorded (idempotent syncs)."""
        ...

    def list_responsibilities(
        self,
        *,
        status: ResponsibilityStatus | None = None,
        person_handle: str | None = None,
        limit: int = 50,
    ) -> list[Responsibility]: ...

    def search_owners(
        self,
        query: str,
        *,
        limit: int = 10,
        subject_type: SubjectType | None = None,
        include_stale: bool = True,
    ) -> list[SearchHit]: ...

    # Local API token management
    def create_token(
        self,
        *,
        label: str,
        handle: str,
        roles: list[str] | None = None,
    ) -> tuple[ApiTokenRecord, str]: ...

    def verify_token(self, raw_token: str) -> ApiTokenRecord | None: ...

    def list_tokens(self) -> list[ApiTokenRecord]: ...

    def revoke_token(self, token_id: str) -> bool: ...
