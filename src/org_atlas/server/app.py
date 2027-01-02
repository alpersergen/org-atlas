"""FastAPI + MCPServer application factory with pluggable auth, storage, and embeddings."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field
from starlette.routing import Route

from org_atlas import __version__
from org_atlas.auth.base import AuthenticationError, AuthProvider
from org_atlas.auth.local import extract_bearer_token
from org_atlas.auth.oidc import exchange_obo_token
from org_atlas.config import Settings
from org_atlas.connectors.azure_devops import ADO_SCOPE, AzureDevOpsConnector
from org_atlas.connectors.sync import run_sync
from org_atlas.context import reset_current_principal, set_current_principal
from org_atlas.embeddings.base import EmbeddingProvider
from org_atlas.models import (
    DecisionStatus,
    InteractionType,
    Principal,
    RelationType,
    ResponsibilityStatus,
    SubjectType,
)
from org_atlas.registry import load_provider_class
from org_atlas.search.base import SearchIndex
from org_atlas.server.tools import register_tools
from org_atlas.service import OrgAtlasService
from org_atlas.storage.base import OrgStore
from org_atlas.telemetry import configure_telemetry, record_auth_failure


class ProposeResponsibilityRequest(BaseModel):
    """Payload for proposing an inferred responsibility from CI/CD or git hooks."""

    subject_name: str = Field(..., min_length=1, max_length=200)
    summary: str = Field(..., min_length=1, max_length=1000)
    relation: RelationType = RelationType.MAINTAINS
    subject_type: SubjectType = SubjectType.REPO
    person_handle: str | None = None
    person_name: str | None = None
    source: str = Field(default="ci:pr_merge", min_length=1, max_length=80)
    reference_ref: str | None = Field(default=None, max_length=300)
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    access_request_url: str | None = Field(default=None, max_length=1000)
    approval_group: str | None = Field(default=None, max_length=255)
    deduplicate: bool = True


class PrMergeRequest(BaseModel):
    """Batch payload sent by a CI/CD pipeline when a pull request is merged."""

    repo: str = Field(..., min_length=1, max_length=200)
    pr_number: int | str
    title: str = Field(..., min_length=1, max_length=300)
    author_handle: str = Field(..., min_length=1, max_length=200)
    author_name: str | None = None
    reviewer_handles: list[str] = Field(default_factory=list)
    summary: str | None = Field(default=None, max_length=1000)
    subject_type: SubjectType = SubjectType.REPO
    source: str = Field(default="ci:pr_merge", min_length=1, max_length=80)
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)


class RecordDecisionRequest(BaseModel):
    """Payload for recording or updating a structured ADR for a subject."""

    subject_name: str = Field(..., min_length=1, max_length=200)
    subject_type: SubjectType = SubjectType.REPO
    adr_key: str = Field(..., min_length=1, max_length=64)
    title: str = Field(..., min_length=1, max_length=255)
    context: str = Field(..., min_length=1, max_length=20000)
    decision: str = Field(..., min_length=1, max_length=20000)
    consequences: str = Field(default="", max_length=20000)
    status: DecisionStatus = DecisionStatus.PROPOSED
    author_handle: str | None = Field(default=None, max_length=255)
    source: str = Field(default="api", min_length=1, max_length=128)
    source_path: str | None = Field(default=None, max_length=512)
    source_url: str | None = Field(default=None, max_length=1024)
    decided_at: str | None = Field(default=None, max_length=64)


class UpdateDecisionStatusRequest(BaseModel):
    status: DecisionStatus


class ProposeInteractionRequest(BaseModel):
    """Payload for proposing a directed subject-to-subject interaction edge."""

    source_subject_name: str = Field(..., min_length=1, max_length=200)
    source_subject_type: SubjectType = SubjectType.REPO
    target_subject_name: str = Field(..., min_length=1, max_length=200)
    target_subject_type: SubjectType = SubjectType.SERVICE
    relation: InteractionType
    summary: str = Field(..., min_length=1, max_length=1000)
    protocol: str | None = Field(default=None, max_length=128)
    source: str = Field(default="api", min_length=1, max_length=128)
    reference_ref: str | None = Field(default=None, max_length=512)
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)


class SyncAzureDevOpsRequest(BaseModel):
    """Options for triggering an Azure DevOps sync (uses Entra ID OBO by default)."""

    projects: list[str] | None = None
    include_repo_metadata: bool | None = None
    use_obo: bool = True
    dry_run: bool = False


def build_components(
    settings: Settings | None = None,
    *,
    store: OrgStore | None = None,
    search_index: SearchIndex | None = None,
    auth_provider: AuthProvider | None = None,
    embedder: EmbeddingProvider | None = None,
) -> tuple[Settings, OrgStore, SearchIndex, AuthProvider, EmbeddingProvider]:
    """Instantiate configured providers via Python entry points (with explicit overrides)."""
    cfg = settings or Settings()

    if embedder is None:
        emb_cls = load_provider_class("org_atlas.embeddings", cfg.embedding_provider)
        embedder = emb_cls(settings=cfg)

    if store is None:
        store_cls = load_provider_class("org_atlas.storage", cfg.storage_provider)
        store = store_cls(settings=cfg, embedder=embedder)

    if search_index is None:
        search_cls = load_provider_class("org_atlas.search", cfg.search_provider)
        search_index = search_cls(settings=cfg, store=store, embedder=embedder)

    if auth_provider is None:
        auth_cls = load_provider_class("org_atlas.auth", cfg.auth_provider)
        auth_provider = auth_cls(settings=cfg, store=store)

    return cfg, store, search_index, auth_provider, embedder


def create_app(
    settings: Settings | None = None,
    *,
    store: OrgStore | None = None,
    search_index: SearchIndex | None = None,
    auth_provider: AuthProvider | None = None,
    embedder: EmbeddingProvider | None = None,
    stateless_mcp: bool = True,
) -> FastAPI:
    """Create a FastAPI app mounting the authenticated Org Atlas MCP server at ``/mcp``."""
    cfg, resolved_store, resolved_search, resolved_auth, resolved_embedder = build_components(
        settings,
        store=store,
        search_index=search_index,
        auth_provider=auth_provider,
        embedder=embedder,
    )
    service = OrgAtlasService(resolved_store, resolved_search)
    configure_telemetry(cfg)

    mcp = MCPServer(
        name="org-atlas",
        version=__version__,
        instructions=(
            "Org Atlas maps who owns, maintains, grants access to, reviews, or knows systems across the org, "
            "plus Architectural Decision Records (ADRs) and system-to-system interactions. "
            "Call `who_owns` before interrupting teammates asynchronously, `who_grants_access` to find "
            "access approvers, `get_decisions` before changing architecture, and `get_system_interactions` "
            "to inspect blast radius. Call `propose_responsibility`, `record_decision`, and "
            "`propose_interaction` after meaningful work using concise, secret-free summaries."
        ),
    )
    register_tools(mcp, service)

    transport_security = None
    if cfg.allowed_hosts:
        transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=cfg.allowed_hosts,
        )

    mcp_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=stateless_mcp,
        json_response=True,
        transport_security=transport_security,
        host=cfg.host,
    )
    mcp_route = next((r for r in mcp_app.routes if isinstance(r, Route) and r.path == "/mcp"), None)
    if mcp_route is not None:
        mcp_app.router.routes.append(Route("/mcp/", endpoint=mcp_route.endpoint))

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            resolved_store.close()

    app = FastAPI(
        title="Org Atlas",
        version=__version__,
        description="Self-hostable org responsibility registry and MCP server.",
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.store = resolved_store
    app.state.search_index = resolved_search
    app.state.service = service
    app.state.auth = resolved_auth
    app.state.embedder = resolved_embedder
    app.state.mcp = mcp

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):
        path = request.url.path
        if path in {"/", "/ui", "/health", "/docs", "/openapi.json", "/redoc"}:
            return await call_next(request)

        try:
            principal = resolved_auth.authenticate(request.headers)
        except AuthenticationError as exc:
            reason = "missing" if not request.headers.get("authorization") else "invalid"
            record_auth_failure(resolved_auth.name, reason)
            return JSONResponse(status_code=401, content={"detail": str(exc)})

        token = set_current_principal(principal)
        request.state.principal = principal
        try:
            return await call_next(request)
        finally:
            reset_current_principal(token)

    def current_user(request: Request) -> Principal:
        principal = getattr(request.state, "principal", None)
        if principal is None:
            raise HTTPException(status_code=401, detail="Not authenticated")
        return principal

    # ------------------------------------------------------------------
    # Public & REST inspection endpoints
    # ------------------------------------------------------------------

    ui_file = Path(__file__).parent / "static" / "index.html"

    @app.get("/", include_in_schema=False)
    def root_redirect() -> RedirectResponse:
        return RedirectResponse(url="/ui")

    @app.get("/ui", response_class=HTMLResponse, include_in_schema=False)
    def web_ui() -> HTMLResponse:
        return HTMLResponse(content=ui_file.read_text(encoding="utf-8"))

    @app.get("/health")
    def health() -> dict[str, str]:
        return {
            "status": "ok",
            "version": __version__,
            "storage": cfg.storage_provider,
            "search": resolved_search.name,
            "auth": resolved_auth.name,
            "embeddings": resolved_embedder.name,
        }

    @app.get("/api/me")
    def get_me(principal: Principal = Depends(current_user)) -> dict:
        return principal.model_dump(mode="json")

    @app.get("/api/stats")
    def api_stats() -> dict:
        people = resolved_store.list_people()
        subjects = resolved_store.list_subjects()
        responsibilities = resolved_store.list_responsibilities(limit=5000)

        team_counts: dict[str, int] = {}
        for p in people:
            if p.team:
                team_counts[p.team] = team_counts.get(p.team, 0) + 1
        teams = [
            {"name": name, "count": count}
            for name, count in sorted(team_counts.items(), key=lambda kv: (-kv[1], kv[0].lower()))
        ]

        subject_types: dict[str, int] = {}
        for s in subjects:
            key = s.type.value
            subject_types[key] = subject_types.get(key, 0) + 1

        verified = sum(1 for r in responsibilities if r.status == ResponsibilityStatus.VERIFIED)
        inferred = sum(1 for r in responsibilities if r.status == ResponsibilityStatus.INFERRED)
        stale = sum(1 for r in responsibilities if r.status == ResponsibilityStatus.STALE)

        sources: dict[str, int] = {}
        for r in responsibilities:
            if r.latest_source:
                sources[r.latest_source] = sources.get(r.latest_source, 0) + 1

        return {
            "people_count": len(people),
            "subjects_count": len(subjects),
            "teams": teams,
            "subject_types": subject_types,
            "responsibilities": {
                "total": len(responsibilities),
                "verified": verified,
                "inferred": inferred,
                "stale": stale,
            },
            "sources": dict(sorted(sources.items(), key=lambda kv: (-kv[1], kv[0]))),
        }

    @app.get("/api/subjects")
    def api_list_subjects(
        type: SubjectType | None = None,
        q: str | None = None,
    ) -> dict:
        subjects = resolved_store.list_subjects()
        responsibilities = resolved_store.list_responsibilities(limit=5000)

        by_subject: dict[str, list] = {}
        for r in responsibilities:
            by_subject.setdefault(r.subject_id, []).append(r)

        status_rank = {
            ResponsibilityStatus.VERIFIED: 0,
            ResponsibilityStatus.INFERRED: 1,
            ResponsibilityStatus.STALE: 2,
        }
        needle = (q or "").strip().lower()
        items: list[dict] = []
        for s in subjects:
            if type is not None and s.type != type:
                continue
            if needle:
                haystack = " ".join([s.name, s.slug, s.description, *s.aliases]).lower()
                if needle not in haystack:
                    continue
            edges = by_subject.get(s.id, [])
            edges_sorted = sorted(
                edges,
                key=lambda r: (status_rank.get(r.status, 3), -r.confidence, r.person_name.lower()),
            )
            verified_count = sum(1 for r in edges if r.status == ResponsibilityStatus.VERIFIED)
            inferred_count = sum(1 for r in edges if r.status == ResponsibilityStatus.INFERRED)
            stale_count = sum(1 for r in edges if r.status == ResponsibilityStatus.STALE)
            items.append(
                {
                    "id": s.id,
                    "slug": s.slug,
                    "name": s.name,
                    "type": s.type.value,
                    "description": s.description,
                    "aliases": s.aliases,
                    "access_request_url": s.access_request_url,
                    "approval_group": s.approval_group,
                    "owner_count": verified_count + inferred_count,
                    "verified_count": verified_count,
                    "inferred_count": inferred_count,
                    "stale_count": stale_count,
                    "owners": [
                        {
                            "person_handle": r.person_handle,
                            "person_name": r.person_name,
                            "relation": r.relation.value,
                            "status": r.status.value,
                            "confidence": round(r.confidence, 2),
                            "latest_source": r.latest_source,
                        }
                        for r in edges_sorted[:5]
                    ],
                }
            )

        return {"count": len(items), "subjects": items}

    @app.get("/api/search")
    def api_search(
        q: str = Query(..., description="Topic, service, or responsibility query"),
        limit: int = Query(10, ge=1, le=50),
        subject_type: SubjectType | None = None,
        relation: RelationType | None = None,
        include_stale: bool = True,
    ) -> dict:
        hits = service.search_owners(
            q,
            limit=limit,
            subject_type=subject_type,
            relation=relation,
            include_stale=include_stale,
        )
        return {"query": q, "count": len(hits), "results": [h.model_dump(mode="json") for h in hits]}

    @app.get("/api/org-chart")
    def api_org_chart(
        root: str | None = None,
        team: str | None = None,
        max_depth: int = Query(4, ge=1, le=8),
    ) -> dict:
        nodes = resolved_store.get_org_chart(root_handle=root, team=team, max_depth=max_depth)
        return {"roots": [n.model_dump(mode="json") for n in nodes]}

    @app.get("/api/people")
    def api_list_people(team: str | None = None) -> dict:
        people = resolved_store.list_people(team=team)
        return {"count": len(people), "people": [p.model_dump(mode="json") for p in people]}

    @app.get("/api/people/{handle}")
    def api_person_profile(handle: str) -> dict:
        profile = resolved_store.get_person_profile(handle)
        if not profile:
            raise HTTPException(status_code=404, detail="Person not found")
        return profile.model_dump(mode="json")

    @app.get("/api/responsibilities")
    def api_list_responsibilities(
        status: ResponsibilityStatus | None = None,
        person_handle: str | None = None,
        limit: int = Query(50, ge=1, le=200),
    ) -> dict:
        items = resolved_store.list_responsibilities(
            status=status,
            person_handle=person_handle,
            limit=limit,
        )
        return {"count": len(items), "items": [i.model_dump(mode="json") for i in items]}

    @app.post("/api/responsibilities")
    def api_propose_responsibility(
        body: ProposeResponsibilityRequest,
        principal: Principal = Depends(current_user),
    ) -> JSONResponse:
        source = body.source.strip() or "ci:pr_merge"
        if (
            body.deduplicate
            and body.reference_ref
            and service.has_evidence(source=source, reference_ref=body.reference_ref)
        ):
            return JSONResponse(
                status_code=200,
                content={
                    "deduplicated": True,
                    "source": source,
                    "reference_ref": body.reference_ref,
                },
            )
        target_handle = (body.person_handle or principal.handle).strip().lower().lstrip("@")
        target_name = body.person_name or (
            principal.display_name if target_handle == principal.handle else None
        )
        resp, ev = service.propose_responsibility(
            person_handle=target_handle,
            person_name=target_name,
            subject_name=body.subject_name,
            subject_type=body.subject_type,
            relation=body.relation,
            summary=body.summary,
            source=source,
            reference_ref=body.reference_ref,
            created_by=principal.handle,
            status=ResponsibilityStatus.INFERRED,
            confidence=body.confidence,
            access_request_url=body.access_request_url,
            approval_group=body.approval_group,
        )
        return JSONResponse(
            status_code=201,
            content={
                "deduplicated": False,
                "responsibility": resp.model_dump(mode="json"),
                "evidence": ev.model_dump(mode="json"),
            },
        )

    @app.post("/api/responsibilities/pr-merge")
    def api_pr_merge(
        body: PrMergeRequest,
        principal: Principal = Depends(current_user),
    ) -> dict:
        source = body.source.strip() or "ci:pr_merge"
        author = body.author_handle.strip().lower().lstrip("@")
        recorded: list[dict] = []
        skipped: list[dict] = []

        author_ref = f"pr:{body.repo}#{body.pr_number}:author"
        if service.has_evidence(source=source, reference_ref=author_ref):
            skipped.append({"person_handle": author, "relation": "maintains", "reference_ref": author_ref})
        else:
            author_summary = body.summary or f"Merged PR #{body.pr_number}: {body.title[:160]}"
            resp, ev = service.propose_responsibility(
                person_handle=author,
                person_name=body.author_name,
                subject_name=body.repo,
                subject_type=body.subject_type,
                relation=RelationType.MAINTAINS,
                summary=author_summary,
                source=source,
                reference_ref=author_ref,
                created_by=principal.handle,
                status=ResponsibilityStatus.INFERRED,
                confidence=body.confidence,
            )
            recorded.append(
                {
                    "person_handle": resp.person_handle,
                    "relation": resp.relation.value,
                    "responsibility_id": resp.id,
                    "evidence_id": ev.id,
                    "reference_ref": author_ref,
                }
            )

        seen_reviewers: set[str] = set()
        for raw_reviewer in body.reviewer_handles:
            reviewer = raw_reviewer.strip().lower().lstrip("@")
            if not reviewer or reviewer == author or reviewer in seen_reviewers:
                continue
            seen_reviewers.add(reviewer)
            review_ref = f"pr:{body.repo}#{body.pr_number}:review:{reviewer}"
            if service.has_evidence(source=source, reference_ref=review_ref):
                skipped.append({"person_handle": reviewer, "relation": "reviews", "reference_ref": review_ref})
                continue
            resp, ev = service.propose_responsibility(
                person_handle=reviewer,
                subject_name=body.repo,
                subject_type=body.subject_type,
                relation=RelationType.REVIEWS,
                summary=f"Reviewed merged PR #{body.pr_number}: {body.title[:160]}",
                source=source,
                reference_ref=review_ref,
                created_by=principal.handle,
                status=ResponsibilityStatus.INFERRED,
                confidence=body.confidence,
            )
            recorded.append(
                {
                    "person_handle": resp.person_handle,
                    "relation": resp.relation.value,
                    "responsibility_id": resp.id,
                    "evidence_id": ev.id,
                    "reference_ref": review_ref,
                }
            )

        return {
            "repo": body.repo,
            "pr_number": str(body.pr_number),
            "source": source,
            "recorded": recorded,
            "skipped": skipped,
        }

    @app.post("/api/responsibilities/{responsibility_id}/confirm")
    def api_confirm_responsibility(
        responsibility_id: str,
        summary: str | None = None,
        relation: RelationType | None = None,
        principal: Principal = Depends(current_user),
    ) -> dict:
        updated = service.confirm_responsibility(
            responsibility_id=responsibility_id,
            confirmed_by=principal.handle,
            summary=summary,
            relation=relation,
        )
        if not updated:
            raise HTTPException(status_code=404, detail="Responsibility not found")
        return updated.model_dump(mode="json")

    @app.post("/api/responsibilities/{responsibility_id}/stale")
    def api_flag_stale(
        responsibility_id: str,
        reason: str = Query(..., min_length=2),
        principal: Principal = Depends(current_user),
    ) -> dict:
        updated = service.flag_stale(
            responsibility_id=responsibility_id,
            flagged_by=principal.handle,
            reason=reason,
        )
        if not updated:
            raise HTTPException(status_code=404, detail="Responsibility not found")
        return updated.model_dump(mode="json")

    @app.get("/api/decisions")
    def api_list_decisions(
        subject: str | None = None,
        status: DecisionStatus | None = None,
        q: str | None = None,
        limit: int = Query(50, ge=1, le=200),
    ) -> dict:
        items = service.list_decisions(subject=subject, status=status, query=q, limit=limit)
        return {"count": len(items), "decisions": [d.model_dump(mode="json") for d in items]}

    @app.post("/api/decisions", status_code=201)
    def api_record_decision(
        body: RecordDecisionRequest,
        principal: Principal = Depends(current_user),
    ) -> dict:
        rec = service.upsert_decision(
            subject_name=body.subject_name,
            subject_type=body.subject_type,
            adr_key=body.adr_key,
            title=body.title,
            context=body.context,
            decision=body.decision,
            consequences=body.consequences,
            status=body.status,
            author_handle=body.author_handle or principal.handle,
            source=body.source,
            source_path=body.source_path,
            source_url=body.source_url,
            decided_at=body.decided_at,
        )
        return rec.model_dump(mode="json")

    @app.post("/api/decisions/{decision_id}/status")
    def api_update_decision_status(
        decision_id: str,
        body: UpdateDecisionStatusRequest,
    ) -> dict:
        updated = service.update_decision_status(decision_id=decision_id, status=body.status)
        if not updated:
            raise HTTPException(status_code=404, detail="Decision not found")
        return updated.model_dump(mode="json")

    @app.get("/api/interactions")
    def api_list_interactions(
        subject: str | None = None,
        status: ResponsibilityStatus | None = None,
        limit: int = Query(100, ge=1, le=500),
    ) -> dict:
        items = service.list_interactions(subject=subject, status=status, limit=limit)
        return {"count": len(items), "interactions": [i.model_dump(mode="json") for i in items]}

    @app.post("/api/interactions", status_code=201)
    def api_propose_interaction(
        body: ProposeInteractionRequest,
        principal: Principal = Depends(current_user),
    ) -> dict:
        try:
            rec = service.propose_interaction(
                source_subject_name=body.source_subject_name,
                source_subject_type=body.source_subject_type,
                target_subject_name=body.target_subject_name,
                target_subject_type=body.target_subject_type,
                relation=body.relation,
                summary=body.summary,
                protocol=body.protocol,
                source=body.source,
                reference_ref=body.reference_ref,
                created_by=principal.handle,
                status=ResponsibilityStatus.INFERRED,
                confidence=body.confidence,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return rec.model_dump(mode="json")

    @app.post("/api/interactions/{interaction_id}/confirm")
    def api_confirm_interaction(
        interaction_id: str,
        summary: str | None = None,
        protocol: str | None = None,
        principal: Principal = Depends(current_user),
    ) -> dict:
        updated = service.confirm_interaction(
            interaction_id=interaction_id,
            confirmed_by=principal.handle,
            summary=summary,
            protocol=protocol,
        )
        if not updated:
            raise HTTPException(status_code=404, detail="Interaction not found")
        return updated.model_dump(mode="json")

    @app.post("/api/interactions/{interaction_id}/stale")
    def api_flag_interaction_stale(
        interaction_id: str,
        reason: str = Query(..., min_length=2),
        principal: Principal = Depends(current_user),
    ) -> dict:
        updated = service.flag_interaction_stale(
            interaction_id=interaction_id,
            flagged_by=principal.handle,
            reason=reason,
        )
        if not updated:
            raise HTTPException(status_code=404, detail="Interaction not found")
        return updated.model_dump(mode="json")

    @app.get("/api/subjects/{slug}/topology")
    def api_subject_topology(slug: str) -> dict:
        topology = service.get_system_topology(slug)
        if not topology:
            raise HTTPException(status_code=404, detail="Subject not found")
        decisions = service.list_decisions(subject=topology.subject.slug, limit=100)
        return {
            **topology.model_dump(mode="json"),
            "decisions": [d.model_dump(mode="json") for d in decisions],
        }

    @app.post("/api/sync/azure_devops")
    def api_sync_azure_devops(
        body: SyncAzureDevOpsRequest,
        request: Request,
    ) -> dict:
        updates: dict = {}
        if body.projects is not None:
            updates["azure_devops_projects"] = body.projects
        if body.include_repo_metadata is not None:
            updates["azure_devops_include_repo_metadata"] = body.include_repo_metadata
        sync_cfg = cfg.model_copy(update=updates) if updates else cfg

        delegated_token: str | None = None
        if body.use_obo:
            user_jwt = extract_bearer_token(request.headers)
            if not user_jwt:
                raise HTTPException(status_code=401, detail="Missing bearer token for Entra ID OBO sync.")
            try:
                delegated_token = exchange_obo_token(sync_cfg, user_assertion=user_jwt, scope=ADO_SCOPE)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except AuthenticationError as exc:
                raise HTTPException(status_code=401, detail=str(exc)) from exc

        try:
            connector = AzureDevOpsConnector(sync_cfg, access_token=delegated_token)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        report = run_sync(service, connector, dry_run=body.dry_run)
        return report.model_dump(mode="json")

    # Mount MCP Streamable HTTP endpoint at /mcp (and /mcp/ without redirect)
    app.mount("/", mcp_app)
    return app
