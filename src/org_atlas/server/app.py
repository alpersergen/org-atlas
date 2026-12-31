"""FastAPI + MCPServer application factory with pluggable auth, storage, and embeddings."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from org_atlas import __version__
from org_atlas.auth.base import AuthenticationError, AuthProvider
from org_atlas.config import Settings
from org_atlas.context import reset_current_principal, set_current_principal
from org_atlas.embeddings.base import EmbeddingProvider
from org_atlas.models import (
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
            "Org Atlas maps who owns, maintains, reviews, or knows systems across the org. "
            "Call `who_owns` before interrupting teammates asynchronously, and call "
            "`propose_responsibility` after meaningful work using concise, secret-free summaries. "
            "Agent-submitted updates are always stored as `inferred`."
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
        streamable_http_path="/",
        stateless_http=stateless_mcp,
        json_response=True,
        transport_security=transport_security,
        host=cfg.host,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        async with mcp.session_manager.run():
            yield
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

    @app.get("/api/search")
    def api_search(
        q: str = Query(..., description="Topic, service, or responsibility query"),
        limit: int = Query(10, ge=1, le=50),
        subject_type: SubjectType | None = None,
        include_stale: bool = True,
    ) -> dict:
        hits = service.search_owners(
            q,
            limit=limit,
            subject_type=subject_type,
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

    # Mount MCP Streamable HTTP endpoint at /mcp
    app.mount("/mcp", mcp_app)
    return app
