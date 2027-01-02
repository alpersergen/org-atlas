"""Storage backend protocol."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any, Protocol, runtime_checkable

from org_atlas.models import (
    ApiTokenRecord,
    ConnectedSystem,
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
    utc_now,
)

_SLUG_RE = re.compile(r"[^a-z0-9]+")

RELATION_WEIGHTS: dict[RelationType, float] = {
    RelationType.OWNS: 1.25,
    RelationType.GRANTS_ACCESS: 1.20,
    RelationType.ESCALATION: 1.18,
    RelationType.MAINTAINS: 1.12,
    RelationType.REVIEWS: 1.0,
    RelationType.KNOWS: 0.92,
}

STATUS_WEIGHTS: dict[ResponsibilityStatus, float] = {
    ResponsibilityStatus.VERIFIED: 1.2,
    ResponsibilityStatus.INFERRED: 0.95,
    ResponsibilityStatus.STALE: 0.55,
}


def slugify(value: str) -> str:
    """Normalize a subject or handle name into a stable slug."""
    return _SLUG_RE.sub("-", value.strip().lower()).strip("-") or "item"


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def ensure_utc(val: Any) -> datetime | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
    dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_json_list(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(x) for x in val]
    if isinstance(val, str):
        return [str(x) for x in json.loads(val or "[]")]
    return []


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(key, default)
    keys = row.keys()
    return row[key] if key in keys else default


def row_to_person(row: Any) -> Person:
    return Person(
        id=row["id"],
        handle=row["handle"],
        name=row["name"],
        email=_row_get(row, "email"),
        role=_row_get(row, "role"),
        team=_row_get(row, "team"),
        manager_handle=_row_get(row, "manager_handle"),
        timezone=_row_get(row, "timezone"),
        async_prefs=_row_get(row, "async_prefs"),
        active=bool(_row_get(row, "active", True)),
        created_at=ensure_utc(_row_get(row, "created_at")) or utc_now(),
        updated_at=ensure_utc(_row_get(row, "updated_at")) or utc_now(),
    )


def row_to_subject(row: Any) -> Subject:
    return Subject(
        id=row["id"],
        slug=row["slug"],
        name=row["name"],
        type=SubjectType(row["type"]),
        description=_row_get(row, "description") or "",
        aliases=parse_json_list(_row_get(row, "aliases_json")),
        access_request_url=_row_get(row, "access_request_url"),
        approval_group=_row_get(row, "approval_group"),
        created_at=ensure_utc(_row_get(row, "created_at")) or utc_now(),
        updated_at=ensure_utc(_row_get(row, "updated_at")) or utc_now(),
    )


def row_to_evidence(row: Any) -> EvidenceRecord:
    return EvidenceRecord(
        id=row["id"],
        responsibility_id=row["responsibility_id"],
        source=row["source"],
        summary=row["summary"],
        reference_ref=_row_get(row, "reference_ref"),
        created_by=row["created_by"],
        created_at=ensure_utc(_row_get(row, "created_at")) or utc_now(),
    )


def row_to_responsibility(row: Any) -> Responsibility:
    return Responsibility(
        id=row["id"],
        person_id=row["person_id"],
        person_handle=row["person_handle"],
        person_name=row["person_name"],
        subject_id=row["subject_id"],
        subject_slug=row["subject_slug"],
        subject_name=row["subject_name"],
        subject_type=SubjectType(row["subject_type"]),
        relation=RelationType(row["relation"]),
        summary=row["summary"],
        confidence=float(row["confidence"]),
        status=ResponsibilityStatus(row["status"]),
        evidence_count=int(_row_get(row, "evidence_count") or 0),
        latest_source=_row_get(row, "latest_source"),
        last_verified_at=ensure_utc(_row_get(row, "last_verified_at")),
        created_at=ensure_utc(_row_get(row, "created_at")) or utc_now(),
        updated_at=ensure_utc(_row_get(row, "updated_at")) or utc_now(),
    )


def row_to_token(row: Any, *, last_used_at: datetime | None = None) -> ApiTokenRecord:
    return ApiTokenRecord(
        id=row["id"],
        label=row["label"],
        handle=row["handle"],
        roles=parse_json_list(_row_get(row, "roles_json")),
        token_prefix=row["token_prefix"],
        revoked=bool(row["revoked"]),
        created_at=ensure_utc(_row_get(row, "created_at")) or utc_now(),
        last_used_at=last_used_at if last_used_at is not None else ensure_utc(_row_get(row, "last_used_at")),
    )


def row_to_decision(row: Any) -> DecisionRecord:
    return DecisionRecord(
        id=row["id"],
        subject_id=row["subject_id"],
        subject_slug=row["subject_slug"],
        subject_name=row["subject_name"],
        adr_key=row["adr_key"],
        title=row["title"],
        status=DecisionStatus(row["status"]),
        context=row["context"],
        decision=row["decision"],
        consequences=_row_get(row, "consequences") or "",
        author_handle=_row_get(row, "author_handle"),
        source=_row_get(row, "source") or "agent_update",
        source_path=_row_get(row, "source_path"),
        source_url=_row_get(row, "source_url"),
        decided_at=_row_get(row, "decided_at"),
        created_at=ensure_utc(_row_get(row, "created_at")) or utc_now(),
        updated_at=ensure_utc(_row_get(row, "updated_at")) or utc_now(),
    )


def row_to_interaction(row: Any) -> SubjectInteraction:
    return SubjectInteraction(
        id=row["id"],
        source_subject_id=row["source_subject_id"],
        source_subject_slug=row["source_subject_slug"],
        source_subject_name=row["source_subject_name"],
        target_subject_id=row["target_subject_id"],
        target_subject_slug=row["target_subject_slug"],
        target_subject_name=row["target_subject_name"],
        relation=InteractionType(row["relation"]),
        protocol=_row_get(row, "protocol"),
        summary=row["summary"],
        status=ResponsibilityStatus(row["status"]),
        confidence=float(row["confidence"]),
        source=_row_get(row, "source") or "agent_update",
        reference_ref=_row_get(row, "reference_ref"),
        created_by=row["created_by"],
        created_at=ensure_utc(_row_get(row, "created_at")) or utc_now(),
        updated_at=ensure_utc(_row_get(row, "updated_at")) or utc_now(),
    )


def build_system_topology(
    subject: Subject,
    interactions: list[SubjectInteraction],
    subjects_by_id: dict[str, Subject],
    top_owners_by_subject: dict[str, list[str]],
) -> SystemTopology:
    """Split non-stale interactions into upstream (outgoing) and downstream (incoming) edges."""
    upstream: list[ConnectedSystem] = []
    downstream: list[ConnectedSystem] = []
    for edge in interactions:
        if edge.status == ResponsibilityStatus.STALE:
            continue
        if edge.source_subject_id == subject.id:
            other = subjects_by_id.get(edge.target_subject_id)
            if other is not None:
                upstream.append(
                    ConnectedSystem(
                        interaction=edge,
                        subject=other,
                        top_owners=top_owners_by_subject.get(other.id, []),
                    )
                )
        elif edge.target_subject_id == subject.id:
            other = subjects_by_id.get(edge.source_subject_id)
            if other is not None:
                downstream.append(
                    ConnectedSystem(
                        interaction=edge,
                        subject=other,
                        top_owners=top_owners_by_subject.get(other.id, []),
                    )
                )
    return SystemTopology(subject=subject, upstream=upstream, downstream=downstream)


def build_org_chart_nodes(
    people: list[Person],
    top_subjects: dict[str, list[str]],
    *,
    root_handle: str | None = None,
    max_depth: int = 4,
    fallback_root: Person | None = None,
) -> list[OrgChartNode]:
    """Build a cycle-safe org chart tree from flat Person rows and top subjects."""
    by_handle = {p.handle: p for p in people}
    children: dict[str, list[Person]] = {}
    for p in people:
        if p.manager_handle and p.manager_handle in by_handle:
            children.setdefault(p.manager_handle, []).append(p)

    def build(person: Person, depth: int, seen: set[str]) -> OrgChartNode:
        if depth >= max_depth or person.handle in seen:
            return OrgChartNode(person=person, top_subjects=top_subjects.get(person.handle, []))
        next_seen = seen | {person.handle}
        return OrgChartNode(
            person=person,
            top_subjects=top_subjects.get(person.handle, []),
            reports=[
                build(c, depth + 1, next_seen)
                for c in sorted(children.get(person.handle, []), key=lambda x: x.name)
                if c.handle not in next_seen
            ],
        )

    if root_handle:
        key = root_handle.strip().lower().lstrip("@")
        root = by_handle.get(key) or fallback_root
        return [build(root, 0, set())] if root else []

    roots = [p for p in people if not p.manager_handle or p.manager_handle not in by_handle]
    return [build(r, 0, set()) for r in sorted(roots, key=lambda x: x.name)]


def resolve_responsibility_update(
    *,
    existing_status: ResponsibilityStatus,
    existing_confidence: float,
    existing_summary: str,
    incoming_status: ResponsibilityStatus,
    incoming_summary: str,
    incoming_confidence: float | None,
    evidence_confidence_boost: float,
    max_inferred_confidence: float,
) -> tuple[ResponsibilityStatus, float, str]:
    """Compute next (status, confidence, summary) without downgrading verified entries."""
    new_status = existing_status
    if existing_status == ResponsibilityStatus.STALE and incoming_status != ResponsibilityStatus.STALE:
        new_status = incoming_status
    elif incoming_status == ResponsibilityStatus.VERIFIED:
        new_status = ResponsibilityStatus.VERIFIED

    if new_status == ResponsibilityStatus.VERIFIED:
        new_conf = max(existing_confidence, 0.92 if incoming_confidence is None else incoming_confidence)
    else:
        new_conf = min(
            max_inferred_confidence,
            max(existing_confidence + evidence_confidence_boost, incoming_confidence or 0.0),
        )

    new_summary = incoming_summary.strip()
    if existing_status == ResponsibilityStatus.VERIFIED and incoming_status != ResponsibilityStatus.VERIFIED:
        new_summary = existing_summary
    return new_status, new_conf, new_summary


def initial_responsibility_confidence(
    *,
    status: ResponsibilityStatus,
    confidence: float | None,
    default_inferred_confidence: float,
) -> float:
    if confidence is not None:
        return confidence
    return 0.92 if status == ResponsibilityStatus.VERIFIED else default_inferred_confidence


def score_search_hit(
    *,
    row: Any,
    resp: Responsibility,
    query: str,
    keyword_score: float,
    semantic_score: float,
    stale_after_days: int,
    now: datetime,
    recent_evidence: list[EvidenceRecord] | None = None,
) -> SearchHit | None:
    """Apply shared relevance threshold, freshness decay, and weighting to a search row."""
    relevance = 0.55 * keyword_score + 0.45 * semantic_score
    if query.strip() and relevance < 0.05:
        return None

    stale_days = max(1, stale_after_days)
    anchor = resp.last_verified_at or resp.updated_at
    age_days = max(0.0, (now - anchor).total_seconds() / 86400.0)
    is_stale = resp.status == ResponsibilityStatus.STALE or age_days > stale_days
    freshness = max(0.35, 1.0 - (age_days / (stale_days * 2.5)))
    final_score = (
        (relevance if query.strip() else 1.0)
        * RELATION_WEIGHTS.get(resp.relation, 1.0)
        * STATUS_WEIGHTS.get(resp.status, 1.0)
        * (0.5 + 0.5 * resp.confidence)
        * freshness
    )
    return SearchHit(
        score=round(final_score, 4),
        keyword_score=round(keyword_score, 4),
        semantic_score=round(semantic_score, 4),
        freshness_factor=round(freshness, 4),
        is_stale=is_stale,
        responsibility=resp,
        person=Person(
            id=row["p_id"],
            handle=row["person_handle"],
            name=row["person_name"],
            email=_row_get(row, "p_email"),
            role=_row_get(row, "p_role"),
            team=_row_get(row, "p_team"),
            manager_handle=_row_get(row, "p_manager_handle"),
            timezone=_row_get(row, "p_timezone"),
            async_prefs=_row_get(row, "p_async_prefs"),
            active=bool(_row_get(row, "p_active", True)),
            created_at=ensure_utc(_row_get(row, "p_created_at")) or utc_now(),
            updated_at=ensure_utc(_row_get(row, "p_updated_at")) or utc_now(),
        ),
        subject=Subject(
            id=row["s_id"],
            slug=row["subject_slug"],
            name=row["subject_name"],
            type=SubjectType(row["subject_type"]),
            description=_row_get(row, "s_description") or "",
            aliases=parse_json_list(_row_get(row, "s_aliases_json")),
            access_request_url=_row_get(row, "s_access_request_url"),
            approval_group=_row_get(row, "s_approval_group"),
            created_at=ensure_utc(_row_get(row, "s_created_at")) or utc_now(),
            updated_at=ensure_utc(_row_get(row, "s_updated_at")) or utc_now(),
        ),
        recent_evidence=recent_evidence or [],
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
        access_request_url: str | None = None,
        approval_group: str | None = None,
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
        access_request_url: str | None = None,
        approval_group: str | None = None,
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
        relation: RelationType | None = None,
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

    # Architectural Decision Records (ADRs)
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
    ) -> DecisionRecord: ...

    def list_decisions(
        self,
        *,
        subject: str | None = None,
        status: DecisionStatus | None = None,
        query: str | None = None,
        limit: int = 50,
    ) -> list[DecisionRecord]: ...

    def update_decision_status(
        self,
        *,
        decision_id: str,
        status: DecisionStatus,
    ) -> DecisionRecord | None: ...

    # Subject-to-subject interactions (topology / blast radius)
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
    ) -> SubjectInteraction: ...

    def list_interactions(
        self,
        *,
        subject: str | None = None,
        status: ResponsibilityStatus | None = None,
        limit: int = 100,
    ) -> list[SubjectInteraction]: ...

    def confirm_interaction(
        self,
        *,
        interaction_id: str,
        confirmed_by: str,
        summary: str | None = None,
        protocol: str | None = None,
    ) -> SubjectInteraction | None: ...

    def flag_interaction_stale(
        self,
        *,
        interaction_id: str,
        flagged_by: str,
        reason: str,
    ) -> SubjectInteraction | None: ...

    def get_system_topology(self, subject_name_or_slug: str) -> SystemTopology | None: ...
