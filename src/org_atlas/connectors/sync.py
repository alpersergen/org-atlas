"""Applies connector output to Org Atlas idempotently."""

from __future__ import annotations

from org_atlas.connectors.base import Connector, PersonRecord, SyncReport
from org_atlas.models import Person, ResponsibilityStatus
from org_atlas.service import OrgAtlasService

_PERSON_FIELDS = ("name", "email", "role", "team", "manager_handle", "timezone")


def _normalize(handle: str) -> str:
    return handle.strip().lower().lstrip("@")


def _diff(existing: Person, record: PersonRecord) -> list[str]:
    changed = []
    for field in _PERSON_FIELDS:
        new = getattr(record, field)
        if field == "manager_handle" and new:
            new = _normalize(new)
        if new is not None and new != getattr(existing, field):
            changed.append(field)
    if record.active != existing.active:
        changed.append("active")
    return changed


def _domain(handle: str) -> str | None:
    return handle.rsplit("@", 1)[1] if "@" in handle else None


def run_sync(
    service: OrgAtlasService,
    connector: Connector,
    *,
    dry_run: bool = False,
    deactivate_missing: bool = False,
) -> SyncReport:
    """Upsert people and propose inferred responsibilities from a connector.

    - People: only fields the source provides are written; unchanged people are skipped.
    - Ownership: always ``inferred``; a (source, reference_ref) pair is ingested once.
    - ``deactivate_missing`` deactivates active people absent from the source, limited to
      email-style handles in the same domains the source returned (never seeded/local handles).
    """
    report = SyncReport(connector=connector.name, dry_run=dry_run)
    source = f"connector:{connector.name}"

    seen: set[str] = set()
    for record in connector.fetch_people():
        handle = _normalize(record.handle)
        seen.add(handle)
        existing = service.get_person(handle)
        if existing is None:
            report.people_created += 1
            report.changes.append(f"+ person {handle}")
        else:
            changed = _diff(existing, record)
            if not changed:
                report.people_unchanged += 1
                continue
            report.people_updated += 1
            report.changes.append(f"~ person {handle}: {', '.join(changed)}")
        if not dry_run:
            service.upsert_person(**record.model_dump(exclude={"handle"}), handle=handle)

    if deactivate_missing and seen:
        domains = {d for d in (_domain(h) for h in seen) if d}
        for person in service.list_people():
            if person.handle in seen or _domain(person.handle) not in domains:
                continue
            report.people_deactivated += 1
            report.changes.append(f"- person {person.handle}")
            if not dry_run:
                service.upsert_person(handle=person.handle, name=person.name, active=False)

    for item in connector.fetch_ownership():
        if service.has_evidence(source=source, reference_ref=item.reference_ref):
            report.ownership_skipped += 1
            continue
        report.ownership_proposed += 1
        report.changes.append(
            f"+ {item.relation.value} {_normalize(item.person_handle)} -> {item.subject_name}"
        )
        if not dry_run:
            service.propose_responsibility(
                person_handle=item.person_handle,
                person_name=item.person_name,
                subject_name=item.subject_name,
                subject_type=item.subject_type,
                relation=item.relation,
                summary=item.summary,
                source=source,
                reference_ref=item.reference_ref,
                created_by=source,
                status=ResponsibilityStatus.INFERRED,
                confidence=item.confidence,
                access_request_url=item.access_request_url,
                approval_group=item.approval_group,
            )

    fetch_decisions = getattr(connector, "fetch_decisions", None)
    if callable(fetch_decisions):
        for dec in fetch_decisions():
            report.decisions_upserted += 1
            report.changes.append(f"+ decision {dec.subject_name}/{dec.adr_key}: {dec.title}")
            if not dry_run:
                service.upsert_decision(
                    subject_name=dec.subject_name,
                    subject_type=dec.subject_type,
                    adr_key=dec.adr_key,
                    title=dec.title,
                    context=dec.context,
                    decision=dec.decision,
                    consequences=dec.consequences,
                    status=dec.status,
                    author_handle=dec.author_handle,
                    source=source,
                    source_path=dec.source_path,
                    source_url=dec.source_url,
                    decided_at=dec.decided_at,
                )

    fetch_interactions = getattr(connector, "fetch_interactions", None)
    if callable(fetch_interactions):
        for inter in fetch_interactions():
            report.interactions_proposed += 1
            report.changes.append(
                f"+ interaction {inter.source_subject_name} -{inter.relation.value}-> {inter.target_subject_name}"
            )
            if not dry_run:
                service.propose_interaction(
                    source_subject_name=inter.source_subject_name,
                    source_subject_type=inter.source_subject_type,
                    target_subject_name=inter.target_subject_name,
                    target_subject_type=inter.target_subject_type,
                    relation=inter.relation,
                    summary=inter.summary,
                    protocol=inter.protocol,
                    source=source,
                    reference_ref=inter.reference_ref,
                    created_by=source,
                    status=ResponsibilityStatus.INFERRED,
                    confidence=inter.confidence,
                )

    report.warnings = list(getattr(connector, "warnings", []) or [])
    return report
