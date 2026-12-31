"""Command-line interface for running and administering Org Atlas."""

from __future__ import annotations

import json
import typer
import uvicorn

from org_atlas.config import Settings
from org_atlas.connectors.sync import run_sync
from org_atlas.registry import list_providers, load_provider_class
from org_atlas.seed import seed_demo_data
from org_atlas.server.app import build_components, create_app
from org_atlas.service import OrgAtlasService

app = typer.Typer(
    name="org-atlas",
    help="Self-hostable org responsibility registry and MCP server.",
    no_args_is_help=True,
)
token_app = typer.Typer(help="Manage local bearer API tokens.")
app.add_typer(token_app, name="token")


@app.command()
def init() -> None:
    """Initialize the configured Org Atlas storage backend."""
    settings, store, search_index, _, _ = build_components(Settings())
    store.initialize()
    search_index.ensure_index()
    store.close()
    typer.echo(
        f"Initialized storage={settings.storage_provider} ({settings.sqlite_path}) "
        f"and search={search_index.name}"
    )


@app.command()
def seed() -> None:
    """Seed the local database with a demo engineering org."""
    settings, store, search_index, _, _ = build_components(Settings())
    seed_demo_data(store)
    count = OrgAtlasService(store, search_index).reindex_all(ensure_index=True)
    store.close()
    typer.echo(f"Seeded demo org data into {settings.sqlite_path} (indexed {count} entries)")


@app.command()
def reindex() -> None:
    """Ensure the active SearchIndex schema exists and backfill all responsibilities."""
    settings, store, search_index, _, _ = build_components(Settings())
    count = OrgAtlasService(store, search_index).reindex_all(ensure_index=True)
    store.close()
    typer.echo(f"Reindexed {count} responsibilities into search provider '{search_index.name}'")


@app.command()
def serve(
    host: str | None = typer.Option(None, help="Bind address (overrides ORG_ATLAS_HOST)."),
    port: int | None = typer.Option(None, help="Port to listen on (overrides ORG_ATLAS_PORT)."),
    allow_anonymous: bool = typer.Option(
        False,
        "--allow-anonymous",
        help="Allow unauthenticated local dev calls (do not use in production).",
    ),
) -> None:
    """Start the Org Atlas MCP + REST server."""
    settings = Settings()
    if host:
        settings.host = host
    if port:
        settings.port = port
    if allow_anonymous:
        settings.allow_anonymous_local = True

    fastapi_app = create_app(settings)
    typer.echo(
        f"Org Atlas listening on http://{settings.host}:{settings.port} "
        f"(MCP: /mcp, Auth: {settings.auth_provider}, Storage: {settings.storage_provider}, "
        f"Search: {settings.search_provider}, Embeddings: {settings.embedding_provider})"
    )
    uvicorn.run(fastapi_app, host=settings.host, port=settings.port)


@app.command()
def providers() -> None:
    """List discovered pluggable auth, storage, search, and embedding providers."""
    payload = {
        "auth": list_providers("org_atlas.auth"),
        "storage": list_providers("org_atlas.storage"),
        "search": list_providers("org_atlas.search"),
        "embeddings": list_providers("org_atlas.embeddings"),
        "connectors": list_providers("org_atlas.connectors"),
    }
    typer.echo(json.dumps(payload, indent=2))


@app.command()
def sync(
    connector: str = typer.Argument(..., help="Connector name, e.g. 'microsoft_graph'."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show changes without writing."),
    deactivate_missing: bool = typer.Option(
        False,
        "--deactivate-missing",
        help="Deactivate people in the synced email domains that the source no longer returns.",
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Print every change."),
) -> None:
    """Pull people and ownership signals from an external system (run on a schedule)."""
    settings, store, search_index, _, _ = build_components(Settings())
    try:
        try:
            source = load_provider_class("org_atlas.connectors", connector)(settings)
        except ValueError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        report = run_sync(
            OrgAtlasService(store, search_index),
            source,
            dry_run=dry_run,
            deactivate_missing=deactivate_missing,
        )
    finally:
        store.close()
    if verbose or dry_run:
        for line in report.changes:
            typer.echo(line)
    prefix = "[dry-run] " if dry_run else ""
    typer.echo(
        f"{prefix}{report.connector}: people +{report.people_created} ~{report.people_updated} "
        f"-{report.people_deactivated} ={report.people_unchanged}; "
        f"ownership +{report.ownership_proposed} (skipped {report.ownership_skipped} already ingested)"
    )
    if report.warnings:
        typer.echo(f"{len(report.warnings)} identities could not be mapped (set ORG_ATLAS_IDENTITY_MAP):")
        for line in report.warnings[: None if verbose else 10]:
            typer.echo(f"  {line}")


@app.command()
def search(query: str, limit: int = 5) -> None:
    """Run a quick ownership search via the active SearchIndex."""
    _, store, search_index, _, _ = build_components(Settings())
    hits = OrgAtlasService(store, search_index).search_owners(query, limit=limit)
    store.close()
    if not hits:
        typer.echo("No matching responsibilities found.")
        return
    for hit in hits:
        typer.echo(
            f"[{hit.score:.2f}] @{hit.person.handle} ({hit.responsibility.relation.value}, "
            f"{hit.responsibility.status.value}) -> {hit.subject.name}: {hit.responsibility.summary}"
        )


@app.command("org-chart")
def org_chart(team: str | None = None, root: str | None = None) -> None:
    """Print the org chart as an indented tree."""
    _, store, _, _, _ = build_components(Settings())
    roots = store.get_org_chart(root_handle=root, team=team)
    store.close()

    def render(node, indent: int = 0) -> None:
        prefix = "  " * indent + ("- " if indent else "")
        role = f" — {node.person.role}" if node.person.role else ""
        subjects = f" [{', '.join(node.top_subjects)}]" if node.top_subjects else ""
        typer.echo(f"{prefix}{node.person.name} (@{node.person.handle}){role}{subjects}")
        for report in node.reports:
            render(report, indent + 1)

    for r in roots:
        render(r)


@token_app.command("create")
def token_create(
    handle: str = typer.Option(..., "--handle", "-h", help="Person handle this token acts as."),
    label: str = typer.Option(..., "--label", "-l", help="Short label (e.g. 'Alice laptop')."),
    admin: bool = typer.Option(False, "--admin", help="Grant admin role."),
) -> None:
    """Create a local bearer API token (printed once)."""
    roles = ["member", "admin"] if admin else ["member"]
    _, store, _, _, _ = build_components(Settings())
    record, raw_token = store.create_token(label=label, handle=handle, roles=roles)
    store.close()
    typer.echo(f"Created token {record.id} for @{record.handle} ({record.label})")
    typer.echo(f"Token (save now, shown once): {raw_token}")


@token_app.command("list")
def token_list() -> None:
    """List local API token metadata (secrets are never stored)."""
    _, store, _, _, _ = build_components(Settings())
    tokens = store.list_tokens()
    store.close()
    if not tokens:
        typer.echo("No tokens found.")
        return
    for tok in tokens:
        state = "REVOKED" if tok.revoked else "active"
        typer.echo(
            f"{tok.id}  @{tok.handle:<14}  {tok.token_prefix}...  [{state}]  {tok.label}"
        )


@token_app.command("revoke")
def token_revoke(token_id: str) -> None:
    """Revoke a local API token by ID."""
    _, store, _, _, _ = build_components(Settings())
    ok = store.revoke_token(token_id)
    store.close()
    if not ok:
        typer.echo(f"Token not found: {token_id}")
        raise typer.Exit(code=1)
    typer.echo(f"Revoked token {token_id}")
