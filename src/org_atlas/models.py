"""Core domain models for Org Atlas."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


def utc_now() -> datetime:
    """Return a timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)


class SubjectType(str, Enum):
    SERVICE = "service"
    REPO = "repo"
    DOMAIN = "domain"
    PROCESS = "process"
    TOOL = "tool"
    TEAM = "team"
    OTHER = "other"


class RelationType(str, Enum):
    OWNS = "owns"
    MAINTAINS = "maintains"
    GRANTS_ACCESS = "grants_access"
    KNOWS = "knows"
    REVIEWS = "reviews"
    ESCALATION = "escalation"


class ResponsibilityStatus(str, Enum):
    INFERRED = "inferred"
    VERIFIED = "verified"
    STALE = "stale"


class Principal(BaseModel):
    """Authenticated caller identity returned by any AuthProvider."""

    handle: str
    display_name: str | None = None
    email: str | None = None
    roles: list[str] = Field(default_factory=lambda: ["member"])
    provider: str = "local"
    claims: dict[str, Any] = Field(default_factory=dict)

    @property
    def is_admin(self) -> bool:
        return "admin" in self.roles


class Person(BaseModel):
    """A person in the organization."""

    id: str
    handle: str
    name: str
    email: str | None = None
    role: str | None = None
    team: str | None = None
    manager_handle: str | None = None
    timezone: str | None = None
    async_prefs: str | None = None
    active: bool = True
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class Subject(BaseModel):
    """A system, service, repo, domain, or topic someone can own or know about."""

    id: str
    slug: str
    name: str
    type: SubjectType = SubjectType.DOMAIN
    description: str = ""
    aliases: list[str] = Field(default_factory=list)
    access_request_url: str | None = None
    approval_group: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class Responsibility(BaseModel):
    """Directed edge describing a person's relationship to a subject."""

    id: str
    person_id: str
    person_handle: str
    person_name: str
    subject_id: str
    subject_slug: str
    subject_name: str
    subject_type: SubjectType
    relation: RelationType = RelationType.KNOWS
    summary: str
    confidence: float = Field(ge=0.0, le=1.0, default=0.55)
    status: ResponsibilityStatus = ResponsibilityStatus.INFERRED
    evidence_count: int = 0
    latest_source: str | None = None
    last_verified_at: datetime | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class EvidenceRecord(BaseModel):
    """Immutable append-only note supporting a responsibility edge."""

    id: str
    responsibility_id: str
    source: str = "agent_update"
    summary: str
    reference_ref: str | None = None
    created_by: str
    created_at: datetime = Field(default_factory=utc_now)


class SearchHit(BaseModel):
    """Ranked ownership/knowledge lookup result combining graph, FTS, and vector similarity."""

    score: float
    keyword_score: float
    semantic_score: float
    freshness_factor: float
    is_stale: bool
    responsibility: Responsibility
    person: Person
    subject: Subject
    recent_evidence: list[EvidenceRecord] = Field(default_factory=list)


class PersonProfile(BaseModel):
    """Full profile of a person including reporting context and responsibilities."""

    person: Person
    manager: Person | None = None
    direct_reports: list[Person] = Field(default_factory=list)
    responsibilities: list[Responsibility] = Field(default_factory=list)
    recent_evidence: list[EvidenceRecord] = Field(default_factory=list)


class OrgChartNode(BaseModel):
    """Recursive org chart node with top responsibilities."""

    person: Person
    top_subjects: list[str] = Field(default_factory=list)
    reports: list[OrgChartNode] = Field(default_factory=list)


class ApiTokenRecord(BaseModel):
    """Metadata for a local API token (never includes the raw secret)."""

    id: str
    label: str
    handle: str
    roles: list[str] = Field(default_factory=lambda: ["member"])
    token_prefix: str
    revoked: bool = False
    created_at: datetime = Field(default_factory=utc_now)
    last_used_at: datetime | None = None


class DecisionStatus(str, Enum):
    PROPOSED = "proposed"
    ACCEPTED = "accepted"
    DEPRECATED = "deprecated"
    SUPERSEDED = "superseded"


class DecisionRecord(BaseModel):
    """Structured Architectural Decision Record (ADR) attached to a subject."""

    id: str
    subject_id: str
    subject_slug: str
    subject_name: str
    adr_key: str
    title: str
    status: DecisionStatus = DecisionStatus.PROPOSED
    context: str
    decision: str
    consequences: str = ""
    author_handle: str | None = None
    source: str = "agent_update"
    source_path: str | None = None
    source_url: str | None = None
    decided_at: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class InteractionType(str, Enum):
    CALLS = "calls"
    PUBLISHES_TO = "publishes_to"
    CONSUMES_FROM = "consumes_from"
    DEPENDS_ON = "depends_on"
    READS_FROM = "reads_from"
    WRITES_TO = "writes_to"
    PART_OF = "part_of"


class SubjectInteraction(BaseModel):
    """Directed interaction edge between two subjects (repos, services, projects)."""

    id: str
    source_subject_id: str
    source_subject_slug: str
    source_subject_name: str
    target_subject_id: str
    target_subject_slug: str
    target_subject_name: str
    relation: InteractionType
    protocol: str | None = None
    summary: str
    status: ResponsibilityStatus = ResponsibilityStatus.INFERRED
    confidence: float = Field(ge=0.0, le=1.0, default=0.55)
    source: str = "agent_update"
    reference_ref: str | None = None
    created_by: str
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class ConnectedSystem(BaseModel):
    """Connected subject along with its interaction edge and top active owners."""

    interaction: SubjectInteraction
    subject: Subject
    top_owners: list[str] = Field(default_factory=list)


class SystemTopology(BaseModel):
    """Upstream and downstream interactions for a single subject."""

    subject: Subject
    upstream: list[ConnectedSystem] = Field(default_factory=list)
    downstream: list[ConnectedSystem] = Field(default_factory=list)
