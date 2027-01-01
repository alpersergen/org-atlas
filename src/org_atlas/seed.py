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


_LARGE_ORG_FIRST_NAMES = [
    "Lina", "Marcus", "Priya", "Jonas", "Hana", "Rafael", "Zoe", "Tariq",
    "Clara", "Kenji", "Sofia", "Omar", "Elena", "Devon", "Mina", "Lucas",
    "Ananya", "Noah", "Yuki", "Farah", "Henrik", "Camila", "Amir", "Tessa",
    "Viktor", "Leila", "Ethan", "Nadia", "Mateo", "Mei", "Sander", "Kira",
    "Gabriel", "Ingrid", "Rohan", "Celine", "Bram", "Aisha", "Tomas", "Ruby",
]

_LARGE_ORG_LAST_NAMES = [
    "Lindholm", "Okafor", "Nair", "Weber", "Sato", "Almeida", "Park", "Haddad",
    "Moreau", "Takahashi", "Rossi", "Mansour", "Kowalski", "Brooks", "Cho", "Berg",
    "Mehta", "Fischer", "Tanaka", "Nassar", "Solberg", "Silva", "Farid", "Quinn",
    "Novak", "Rahimi", "Grant", "Benali", "Castro", "Lin", "De Vries", "Holm",
    "Costa", "Nystrom", "Kapoor", "Dupont", "Bakker", "Yusuf", "Jansen", "Hayes",
]

_TIMEZONES = ["UTC-8", "UTC-5", "UTC+0", "UTC+1", "UTC+2", "UTC+3", "UTC+5:30", "UTC+9"]

_ASYNC_PREFS = [
    "Slack thread with trace ID; responds within 4h",
    "GitHub PR comments or #eng-async preferred",
    "Linear ticket comments; no unscheduled calls",
    "Short RFC doc comments; checks messages 2x/day",
    "Email for cross-team requests, Slack for incidents",
    "Async video clips (Loom) or written context first",
    "Morning overlap 09:00-12:00 local time for pairing",
    "Post in team channel with link to failing build",
]

_SOURCES = [
    "manual",
    "agent_update",
    "ci:pr_merge",
    "git_hook:pre_commit",
    "agent_pre_push",
    "connector:azure_devops",
    "connector:jira",
]

_STALE_REASONS = [
    "Moved to Data & ML team",
    "Handed off after Q4 re-org",
    "Legacy pipeline deprecated",
    "Rotated off primary on-call",
]

_LARGE_ORG_SUBJECTS: list[tuple[str, SubjectType, str, list[str]]] = [
    ("auth-service", SubjectType.SERVICE, "OAuth2 / OIDC token issuer, session refresh, and RBAC middleware.", ["Authentication API", "SSO", "auth-svc"]),
    ("billing-webhooks", SubjectType.SERVICE, "Stripe webhook ingestion, idempotency keys, and retry queue.", ["payments webhooks", "invoice callbacks"]),
    ("k8s-platform", SubjectType.TOOL, "Kubernetes clusters, Terraform modules, Helm deployments, and CI runners.", ["kubernetes", "infra", "terraform"]),
    ("api-gateway", SubjectType.SERVICE, "Envoy ingress routing, rate limiting, mTLS policies, and edge auth.", ["envoy", "gateway", "ingress"]),
    ("checkout-service", SubjectType.SERVICE, "Cart pricing, tax calculation, promo engine, and order placement.", ["checkout", "cart-api"]),
    ("ledger-core", SubjectType.SERVICE, "Double-entry accounting ledger, payouts, and balance snapshots.", ["accounting", "ledger"]),
    ("fraud-detector", SubjectType.SERVICE, "Real-time transaction risk scoring and velocity rules.", ["risk-engine", "anti-fraud"]),
    ("feature-store", SubjectType.DOMAIN, "Online/offline ML feature pipelines and schema governance.", ["ml-features", "feast"]),
    ("ml-ranking", SubjectType.SERVICE, "Personalized search and recommendation ranking models.", ["ranking", "recsys"]),
    ("event-bus", SubjectType.TOOL, "Kafka topics, schema registry, DLQ tooling, and stream consumers.", ["kafka", "streaming"]),
    ("observability-stack", SubjectType.TOOL, "OpenTelemetry collectors, Prometheus, Tempo traces, and Grafana.", ["otel", "metrics", "tracing"]),
    ("ci-runners", SubjectType.REPO, "Self-hosted build runners, caching proxies, and pipeline templates.", ["build-infra", "pipelines"]),
    ("design-system", SubjectType.REPO, "Shared UI tokens, accessible React components, and Storybook docs.", ["ui-kit", "tokens"]),
    ("ios-app", SubjectType.REPO, "SwiftUI mobile client, push handling, and App Store release scripts.", ["mobile-ios", "swift"]),
    ("android-app", SubjectType.REPO, "Kotlin/Compose mobile client, offline sync, and Play Console builds.", ["mobile-android", "kotlin"]),
    ("notifications-hub", SubjectType.SERVICE, "Email, SMS, and push fan-out with templating and rate controls.", ["notif", "messaging"]),
    ("search-indexer", SubjectType.SERVICE, "Full-text and vector indexing pipeline for catalog and docs.", ["search", "embeddings"]),
    ("secrets-vault", SubjectType.TOOL, "Secret rotation, KMS envelope encryption, and Workload Identity.", ["vault", "kms"]),
    ("incident-response", SubjectType.PROCESS, "On-call rotation, SEV1 runbooks, postmortems, and statuspage updates.", ["on-call", "sev1"]),
    ("release-train", SubjectType.PROCESS, "Weekly cut schedules, canary rollouts, and rollback checklists.", ["releases", "deployments"]),
    ("onboarding-handbook", SubjectType.OTHER, "New-hire setup guides, architecture primers, and team norms.", ["onboarding", "docs"]),
    ("data-warehouse", SubjectType.DOMAIN, "dbt models, warehouse partitioning, cost controls, and BI marts.", ["analytics", "dbt"]),
    ("billing-reconciliation", SubjectType.TEAM, "Finance-facing reconciliation jobs, audit exports, and chargeback triage.", ["recon", "finance-eng"]),
    ("edge-cdn", SubjectType.SERVICE, "CDN caching rules, WAF policies, and regional failover routing.", ["cdn", "waf"]),
]


def seed_large_demo_org(store: OrgStore, *, count: int = 50) -> dict[str, int]:
    """Deterministically populate a realistic multi-level engineering org.

    Always preserves and includes ``maya``, ``alex``, ``deniz``, and ``sam`` so
    existing local API tokens keep working.
    """
    if count < 4:
        raise ValueError("count must be at least 4")

    def _add(
        handle: str,
        name: str,
        role: str,
        team: str,
        manager_handle: str | None,
        idx: int,
        async_prefs: str | None = None,
        timezone: str | None = None,
    ) -> str:
        store.upsert_person(
            handle=handle,
            name=name,
            email=f"{handle}@acme-eng.dev",
            role=role,
            team=team,
            manager_handle=manager_handle,
            timezone=timezone or _TIMEZONES[idx % len(_TIMEZONES)],
            async_prefs=async_prefs or _ASYNC_PREFS[idx % len(_ASYNC_PREFS)],
        )
        return handle

    # Level 0: Root executive
    people: list[tuple[str, str]] = []  # (handle, team)
    _add(
        "maya", "Maya Chen", "VP of Engineering", "Leadership", None, 0,
        async_prefs="Weekly doc comments or Slack thread; no unscheduled calls",
        timezone="UTC+1",
    )
    people.append(("maya", "Leadership"))

    # Level 1: 3 Directors reporting to maya
    directors = [
        ("elena-ward", "Elena Ward", "Director of Platform & Infra", "Platform"),
        ("omar-farid", "Omar Farid", "Director of Commerce & Payments", "Payments"),
        ("priya-nair", "Priya Nair", "Director of Product & Data", "Core Product"),
    ]
    for i, (h, n, r, t) in enumerate(directors, start=1):
        _add(h, n, r, t, "maya", i)
        people.append((h, t))

    # Level 2: 7 Engineering Managers / Staff Leads across teams
    managers = [
        ("jonas-weber", "Jonas Weber", "Engineering Manager, Cloud Platform", "Platform", "elena-ward"),
        ("hana-sato", "Hana Sato", "Engineering Manager, Developer Experience", "Developer Experience", "elena-ward"),
        ("rafael-almeida", "Rafael Almeida", "Engineering Manager, Auth & Security", "Auth & Security", "elena-ward"),
        ("clara-moreau", "Clara Moreau", "Engineering Manager, Payments", "Payments", "omar-farid"),
        ("kenji-takahashi", "Kenji Takahashi", "Engineering Manager, Data & ML", "Data & ML", "priya-nair"),
        ("sofia-rossi", "Sofia Rossi", "Engineering Manager, Core Product", "Core Product", "priya-nair"),
        ("marcus-okafor", "Marcus Okafor", "Engineering Manager, Mobile", "Mobile", "priya-nair"),
    ]
    for i, (h, n, r, t, mgr) in enumerate(managers, start=4):
        if len(people) >= count:
            break
        _add(h, n, r, t, mgr, i)
        people.append((h, t))

    # Preserve core demo engineers (with sam reporting to alex for a 4th level!)
    core_ics = [
        ("alex", "Alex Rivera", "Staff Platform Engineer", "Platform", "jonas-weber", "GitHub PR review requests or #platform-async", "UTC-5"),
        ("deniz", "Deniz Kaya", "Senior Backend Engineer", "Payments", "clara-moreau", "Slack thread with trace ID; responds within 4h", "UTC+3"),
        ("sam", "Sam Patel", "Backend Engineer", "Platform", "alex", "Async Linear comments preferred", "UTC+0"),
    ]
    for i, (h, n, r, t, mgr, pref, tz) in enumerate(core_ics, start=11):
        if len(people) >= count:
            break
        _add(h, n, r, t, mgr, i, async_prefs=pref, timezone=tz)
        people.append((h, t))

    # Remaining individual contributors distributed evenly across the 7 managers
    role_bands = [
        "Senior Software Engineer",
        "Software Engineer",
        "Staff Engineer",
        "Senior SRE",
        "Backend Engineer",
        "Full-Stack Engineer",
        "Security Engineer",
        "ML Engineer",
        "Mobile Engineer",
        "Platform Engineer",
    ]
    used_handles = {h for h, _ in people}
    seq = 0
    while len(people) < count:
        mgr_handle, _, _, mgr_team, _ = managers[seq % len(managers)]
        first = _LARGE_ORG_FIRST_NAMES[seq % len(_LARGE_ORG_FIRST_NAMES)]
        last = _LARGE_ORG_LAST_NAMES[(seq * 3 + 5) % len(_LARGE_ORG_LAST_NAMES)]
        base_handle = f"{first.lower()}-{last.lower().replace(' ', '-')}"
        handle = base_handle if base_handle not in used_handles else f"{base_handle}-{seq + 1}"
        used_handles.add(handle)
        role = role_bands[seq % len(role_bands)]
        _add(handle, f"{first} {last}", role, mgr_team, mgr_handle, len(people))
        people.append((handle, mgr_team))
        seq += 1

    # Seed subjects across all 7 SubjectTypes
    for s_name, s_type, s_desc, s_aliases in _LARGE_ORG_SUBJECTS:
        store.upsert_subject(name=s_name, type=s_type, description=s_desc, aliases=s_aliases)

    # Map teams to primary subjects so assignments look coherent
    team_subjects: dict[str, list[int]] = {
        "Leadership": [18, 19, 20],
        "Platform": [2, 3, 9, 10, 23],
        "Developer Experience": [11, 12, 19, 20],
        "Auth & Security": [0, 17, 6, 3],
        "Payments": [1, 4, 5, 22],
        "Data & ML": [7, 8, 16, 21],
        "Core Product": [4, 12, 15, 16],
        "Mobile": [13, 14, 15, 12],
    }
    relations = [
        RelationType.OWNS,
        RelationType.MAINTAINS,
        RelationType.REVIEWS,
        RelationType.KNOWS,
        RelationType.ESCALATION,
    ]

    # Seed foundational verified demo edges matching seed_demo_data
    seeded_edges: set[tuple[str, str, str]] = set()
    created_resp_ids: list[str] = []

    def _add_edge(
        p_handle: str,
        subj_idx: int,
        rel: RelationType,
        summary: str,
        status: ResponsibilityStatus,
        source: str,
        ref: str | None,
        by: str,
    ) -> str | None:
        s_name, s_type, _, _ = _LARGE_ORG_SUBJECTS[subj_idx]
        key = (p_handle, s_name, rel.value)
        if key in seeded_edges:
            return None
        seeded_edges.add(key)
        resp, _ = store.propose_responsibility(
            person_handle=p_handle,
            subject_name=s_name,
            subject_type=s_type,
            relation=rel,
            summary=summary,
            source=source,
            reference_ref=ref,
            created_by=by,
            status=status,
        )
        created_resp_ids.append(resp.id)
        return resp.id

    _add_edge(
        "alex", 2, RelationType.OWNS,
        "Owns Kubernetes cluster upgrades, Terraform modules, and zero-downtime Helm rollouts.",
        ResponsibilityStatus.VERIFIED, "manual", None, "maya",
    )
    _add_edge(
        "sam", 0, RelationType.MAINTAINS,
        "Implemented OIDC token refresh rotation and fixed race condition in session cache.",
        ResponsibilityStatus.INFERRED, "agent_update", "pr#412", "sam",
    )
    _add_edge(
        "deniz", 1, RelationType.OWNS,
        "Owns webhook retry backoff, dead-letter queue replay, and reconciliation alerts.",
        ResponsibilityStatus.VERIFIED, "manual", None, "maya",
    )
    _add_edge(
        "deniz", 0, RelationType.REVIEWS,
        "Reviews security-sensitive changes and JWT scope checks on auth-service PRs.",
        ResponsibilityStatus.INFERRED, "ci:pr_merge", "pr#398", "deniz",
    )

    # Guarantee 2 coherent edges per person (plus extra coverage on owners) -> ~100 edges
    summary_templates = {
        RelationType.OWNS: "Primary owner responsible for architecture, SLOs, and roadmap of {s}.",
        RelationType.MAINTAINS: "Maintains core pipelines, bug fixes, and routine upgrades for {s}.",
        RelationType.REVIEWS: "Reviews high-risk PRs, API contracts, and reliability changes on {s}.",
        RelationType.KNOWS: "Deep context on edge cases, historical trade-offs, and debugging {s}.",
        RelationType.ESCALATION: "Designated escalation contact for SEV1/SEV2 incidents affecting {s}.",
    }

    stale_candidates: list[str] = []
    for i, (p_handle, p_team) in enumerate(people):
        pool = team_subjects.get(p_team, [0, 1, 2])
        for slot in range(2):
            subj_idx = pool[(i + slot) % len(pool)]
            s_name = _LARGE_ORG_SUBJECTS[subj_idx][0]
            rel = relations[(i + slot * 2) % len(relations)]
            bucket = (i * 3 + slot) % 10
            if bucket < 5:
                status = ResponsibilityStatus.VERIFIED
                source = "manual"
                ref = None
            else:
                status = ResponsibilityStatus.INFERRED
                source = _SOURCES[(i + slot) % (len(_SOURCES) - 1) + 1]
                ref = f"ref:{s_name}#{(i + 1) * 10 + slot}"
            rid = _add_edge(
                p_handle,
                subj_idx,
                rel,
                summary_templates[rel].format(s=s_name),
                status,
                source,
                ref,
                "maya" if status == ResponsibilityStatus.VERIFIED else p_handle,
            )
            if rid and bucket == 9:
                stale_candidates.append(rid)

    for idx, rid in enumerate(stale_candidates):
        store.flag_stale(
            responsibility_id=rid,
            flagged_by="maya",
            reason=_STALE_REASONS[idx % len(_STALE_REASONS)],
        )

    return {
        "people": len(people),
        "subjects": len(_LARGE_ORG_SUBJECTS),
        "responsibilities": len(created_resp_ids),
    }
