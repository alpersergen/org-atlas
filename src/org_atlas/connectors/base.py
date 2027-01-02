"""Connector protocol and the records connectors emit."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, Field

from org_atlas.models import DecisionStatus, InteractionType, RelationType, SubjectType


class PersonRecord(BaseModel):
    """A person as reported by an external directory. ``None`` fields are left untouched."""

    handle: str
    name: str
    email: str | None = None
    role: str | None = None
    team: str | None = None
    manager_handle: str | None = None
    timezone: str | None = None
    active: bool = True


class OwnershipRecord(BaseModel):
    """An inferred responsibility signal. ``reference_ref`` must be stable for idempotent syncs."""

    person_handle: str
    person_name: str | None = None
    subject_name: str
    subject_type: SubjectType = SubjectType.REPO
    relation: RelationType = RelationType.KNOWS
    summary: str
    reference_ref: str
    confidence: float | None = None
    access_request_url: str | None = None
    approval_group: str | None = None


class DecisionSyncRecord(BaseModel):
    """An ADR parsed from a repository or external system."""

    subject_name: str
    subject_type: SubjectType = SubjectType.REPO
    adr_key: str
    title: str
    status: DecisionStatus = DecisionStatus.PROPOSED
    context: str
    decision: str
    consequences: str = ""
    author_handle: str | None = None
    source_path: str | None = None
    source_url: str | None = None
    decided_at: str | None = None


class InteractionSyncRecord(BaseModel):
    """A directed subject-to-subject interaction detected from a manifest or repo."""

    source_subject_name: str
    source_subject_type: SubjectType = SubjectType.REPO
    target_subject_name: str
    target_subject_type: SubjectType = SubjectType.SERVICE
    relation: InteractionType
    summary: str
    protocol: str | None = None
    reference_ref: str
    confidence: float | None = None


class SyncReport(BaseModel):
    connector: str
    dry_run: bool = False
    people_created: int = 0
    people_updated: int = 0
    people_unchanged: int = 0
    people_deactivated: int = 0
    ownership_proposed: int = 0
    ownership_skipped: int = 0
    decisions_upserted: int = 0
    interactions_proposed: int = 0
    changes: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


@runtime_checkable
class Connector(Protocol):
    """Pulls people and/or ownership signals from an external system.

    Register implementations under the ``org_atlas.connectors`` entry-point group.
    Connectors only read from the source system; all writes go through ``run_sync``.
    An optional ``warnings`` attribute (list of str) is copied into the ``SyncReport``.
    """

    name: str

    def fetch_people(self) -> Iterable[PersonRecord]: ...

    def fetch_ownership(self) -> Iterable[OwnershipRecord]: ...
