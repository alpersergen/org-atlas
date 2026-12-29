"""Seed helper with realistic IT organization data for local exploration."""

from __future__ import annotations

from org_atlas.models import RelationType, ResponsibilityStatus, SubjectType
from org_atlas.storage.base import OrgStore


def seed_demo_data(store: OrgStore) -> None:
    """Populate a sample engineering org with verified and inferred responsibilities."""
    store.upsert_person(
        handle="maya",
        name="Maya Chen",
        role="VP of Engineering",
        team="Leadership",
        timezone="UTC+1",
        async_prefs="Weekly doc comments or Slack thread; no unscheduled calls",
    )
    store.upsert_person(
        handle="alex",
        name="Alex Rivera",
        role="Staff Platform Engineer",
        team="Platform",
        manager_handle="maya",
        timezone="UTC-5",
        async_prefs="GitHub PR review requests or #platform-async",
    )
    store.upsert_person(
        handle="deniz",
        name="Deniz Kaya",
        role="Senior Backend Engineer",
        team="Payments",
        manager_handle="maya",
        timezone="UTC+3",
        async_prefs="Slack thread with trace ID; responds within 4h",
    )
    store.upsert_person(
        handle="sam",
        name="Sam Patel",
        role="Backend Engineer",
        team="Platform",
        manager_handle="alex",
        timezone="UTC+0",
        async_prefs="Async Linear comments preferred",
    )

    store.upsert_subject(
        name="auth-service",
        type=SubjectType.SERVICE,
        description="OAuth2 / OIDC token issuer, session refresh, and RBAC middleware.",
        aliases=["Authentication API", "SSO", "auth-svc"],
    )
    store.upsert_subject(
        name="billing-webhooks",
        type=SubjectType.SERVICE,
        description="Stripe webhook ingestion, idempotency keys, and retry queue.",
        aliases=["payments webhooks", "invoice callbacks"],
    )
    store.upsert_subject(
        name="k8s-platform",
        type=SubjectType.TOOL,
        description="Kubernetes clusters, Terraform modules, Helm deployments, and CI runners.",
        aliases=["kubernetes", "infra", "terraform"],
    )

    store.propose_responsibility(
        person_handle="alex",
        subject_name="k8s-platform",
        subject_type=SubjectType.TOOL,
        relation=RelationType.OWNS,
        summary="Owns Kubernetes cluster upgrades, Terraform modules, and zero-downtime Helm rollouts.",
        source="manual",
        created_by="maya",
        status=ResponsibilityStatus.VERIFIED,
    )
    store.propose_responsibility(
        person_handle="sam",
        subject_name="auth-service",
        subject_type=SubjectType.SERVICE,
        relation=RelationType.MAINTAINS,
        summary="Implemented OIDC token refresh rotation and fixed race condition in session cache.",
        source="agent_update",
        reference_ref="pr#412",
        created_by="sam",
        status=ResponsibilityStatus.INFERRED,
    )
    store.propose_responsibility(
        person_handle="deniz",
        subject_name="billing-webhooks",
        subject_type=SubjectType.SERVICE,
        relation=RelationType.OWNS,
        summary="Owns webhook retry backoff, dead-letter queue replay, and reconciliation alerts.",
        source="manual",
        created_by="maya",
        status=ResponsibilityStatus.VERIFIED,
    )
    store.propose_responsibility(
        person_handle="deniz",
        subject_name="auth-service",
        subject_type=SubjectType.SERVICE,
        relation=RelationType.REVIEWS,
        summary="Reviews security-sensitive changes and JWT scope checks on auth-service PRs.",
        source="agent_update",
        reference_ref="pr#398",
        created_by="deniz",
        status=ResponsibilityStatus.INFERRED,
    )
