"""MCP tool definitions exposed by Org Atlas."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer

from org_atlas.context import get_current_principal
from org_atlas.models import RelationType, ResponsibilityStatus, SubjectType
from org_atlas.service import OrgAtlasService
from org_atlas.storage.base import OrgStore
from org_atlas.telemetry import instrument_tool


def _safe_subject_type(value: str) -> SubjectType:
    try:
        return SubjectType(value.strip().lower())
    except ValueError:
        return SubjectType.DOMAIN


def _safe_relation(value: str) -> RelationType:
    try:
        return RelationType(value.strip().lower())
    except ValueError:
        return RelationType.KNOWS


def register_tools(mcp: MCPServer, store: OrgAtlasService | OrgStore) -> None:
    """Register all Org Atlas lookup and async contribution tools on an MCPServer."""

    def tool(fn):
        return mcp.tool()(instrument_tool(fn))

    @tool
    def who_owns(
        query: str,
        limit: int = 8,
        subject_type: str | None = None,
        include_stale: bool = True,
    ) -> dict[str, Any]:
        """Find who owns, maintains, reviews, or knows about a system, repo, or topic.

        Combines keyword (FTS5), semantic vector similarity, relation authority,
        confidence, and freshness decay. Use this before pinging teammates async.
        """
        parsed_type = _safe_subject_type(subject_type) if subject_type else None
        hits = store.search_owners(
            query,
            limit=max(1, min(limit, 25)),
            subject_type=parsed_type,
            include_stale=include_stale,
        )
        return {
            "query": query,
            "count": len(hits),
            "results": [
                {
                    "score": h.score,
                    "is_stale": h.is_stale,
                    "person": {
                        "handle": h.person.handle,
                        "name": h.person.name,
                        "role": h.person.role,
                        "team": h.person.team,
                        "timezone": h.person.timezone,
                        "async_prefs": h.person.async_prefs,
                    },
                    "subject": {
                        "slug": h.subject.slug,
                        "name": h.subject.name,
                        "type": h.subject.type.value,
                    },
                    "responsibility": {
                        "id": h.responsibility.id,
                        "relation": h.responsibility.relation.value,
                        "status": h.responsibility.status.value,
                        "confidence": round(h.responsibility.confidence, 2),
                        "summary": h.responsibility.summary,
                        "evidence_count": h.responsibility.evidence_count,
                        "latest_source": h.responsibility.latest_source,
                        "last_verified_at": (
                            h.responsibility.last_verified_at.isoformat()
                            if h.responsibility.last_verified_at
                            else None
                        ),
                    },
                    "recent_evidence": [
                        {
                            "source": e.source,
                            "summary": e.summary,
                            "reference_ref": e.reference_ref,
                            "created_at": e.created_at.isoformat(),
                        }
                        for e in h.recent_evidence
                    ],
                }
                for h in hits
            ],
        }

    @tool
    def get_org_chart(
        root_handle: str | None = None,
        team: str | None = None,
        max_depth: int = 4,
    ) -> dict[str, Any]:
        """Return the reporting hierarchy with each person's top active subjects."""
        nodes = store.get_org_chart(
            root_handle=root_handle,
            team=team,
            max_depth=max(1, min(max_depth, 8)),
        )

        def serialize(node) -> dict[str, Any]:
            return {
                "handle": node.person.handle,
                "name": node.person.name,
                "role": node.person.role,
                "team": node.person.team,
                "timezone": node.person.timezone,
                "async_prefs": node.person.async_prefs,
                "top_subjects": node.top_subjects,
                "reports": [serialize(r) for r in node.reports],
            }

        return {"roots": [serialize(n) for n in nodes]}

    @tool
    def get_person_profile(handle: str) -> dict[str, Any]:
        """Return a teammate's profile, manager, direct reports, and responsibilities."""
        profile = store.get_person_profile(handle)
        if not profile:
            return {"found": False, "handle": handle}
        return {
            "found": True,
            "person": profile.person.model_dump(mode="json"),
            "manager": (
                {"handle": profile.manager.handle, "name": profile.manager.name, "role": profile.manager.role}
                if profile.manager
                else None
            ),
            "direct_reports": [
                {"handle": r.handle, "name": r.name, "role": r.role, "team": r.team}
                for r in profile.direct_reports
            ],
            "responsibilities": [
                {
                    "id": r.id,
                    "subject": r.subject_name,
                    "subject_type": r.subject_type.value,
                    "relation": r.relation.value,
                    "status": r.status.value,
                    "confidence": round(r.confidence, 2),
                    "summary": r.summary,
                    "evidence_count": r.evidence_count,
                    "latest_source": r.latest_source,
                }
                for r in profile.responsibilities
            ],
            "recent_evidence": [e.model_dump(mode="json") for e in profile.recent_evidence],
        }

    @tool
    def propose_responsibility(
        subject_name: str,
        summary: str,
        relation: str = "knows",
        subject_type: str = "domain",
        reference_ref: str | None = None,
        person_handle: str | None = None,
        source: str = "agent_update",
    ) -> dict[str, Any]:
        """Record an inferred responsibility update from recent work.

        Defaults to the authenticated caller's handle and status='inferred'.
        Use `source` to tag how it was captured (e.g. 'agent_update', 'agent_pre_push').
        Never include secrets, tokens, or raw source code in `summary`.
        """
        principal = get_current_principal()
        target_handle = (person_handle or principal.handle).strip().lower().lstrip("@")
        clean_source = (source or "agent_update").strip()[:80] or "agent_update"
        resp, evidence = store.propose_responsibility(
            person_handle=target_handle,
            person_name=principal.display_name if target_handle == principal.handle else None,
            subject_name=subject_name,
            subject_type=_safe_subject_type(subject_type),
            relation=_safe_relation(relation),
            summary=summary,
            source=clean_source,
            reference_ref=reference_ref,
            created_by=principal.handle,
            status=ResponsibilityStatus.INFERRED,
        )
        return {
            "responsibility_id": resp.id,
            "person_handle": resp.person_handle,
            "subject": resp.subject_name,
            "relation": resp.relation.value,
            "status": resp.status.value,
            "confidence": round(resp.confidence, 2),
            "source": evidence.source,
            "evidence_id": evidence.id,
            "evidence_count": resp.evidence_count,
        }

    @tool
    def confirm_responsibility(
        responsibility_id: str,
        summary: str | None = None,
        relation: str | None = None,
    ) -> dict[str, Any]:
        """Promote an inferred responsibility edge to verified status."""
        principal = get_current_principal()
        updated = store.confirm_responsibility(
            responsibility_id=responsibility_id,
            confirmed_by=principal.handle,
            summary=summary,
            relation=_safe_relation(relation) if relation else None,
        )
        if not updated:
            return {"updated": False, "responsibility_id": responsibility_id, "error": "Not found"}
        return {
            "updated": True,
            "responsibility_id": updated.id,
            "status": updated.status.value,
            "confidence": round(updated.confidence, 2),
            "summary": updated.summary,
        }

    @tool
    def flag_stale(responsibility_id: str, reason: str) -> dict[str, Any]:
        """Flag an ownership or knowledge entry as outdated (does not delete history)."""
        principal = get_current_principal()
        updated = store.flag_stale(
            responsibility_id=responsibility_id,
            flagged_by=principal.handle,
            reason=reason,
        )
        if not updated:
            return {"updated": False, "responsibility_id": responsibility_id, "error": "Not found"}
        return {
            "updated": True,
            "responsibility_id": updated.id,
            "status": updated.status.value,
            "confidence": round(updated.confidence, 2),
        }

    @tool
    def update_my_profile(
        name: str | None = None,
        role: str | None = None,
        team: str | None = None,
        manager_handle: str | None = None,
        timezone: str | None = None,
        async_prefs: str | None = None,
    ) -> dict[str, Any]:
        """Update the authenticated user's own org profile and async contact preferences."""
        principal = get_current_principal()
        existing = store.get_person(principal.handle)
        person = store.upsert_person(
            handle=principal.handle,
            name=name or (existing.name if existing else principal.display_name or principal.handle),
            email=principal.email,
            role=role,
            team=team,
            manager_handle=manager_handle,
            timezone=timezone,
            async_prefs=async_prefs,
        )
        return person.model_dump(mode="json")

    @tool
    def list_pending_inferred(limit: int = 20) -> dict[str, Any]:
        """List inferred responsibility entries awaiting human verification."""
        items = store.list_responsibilities(
            status=ResponsibilityStatus.INFERRED,
            limit=max(1, min(limit, 100)),
        )
        return {
            "count": len(items),
            "items": [
                {
                    "id": r.id,
                    "person_handle": r.person_handle,
                    "person_name": r.person_name,
                    "subject": r.subject_name,
                    "relation": r.relation.value,
                    "confidence": round(r.confidence, 2),
                    "summary": r.summary,
                    "evidence_count": r.evidence_count,
                    "latest_source": r.latest_source,
                    "updated_at": r.updated_at.isoformat(),
                }
                for r in items
            ],
        }
